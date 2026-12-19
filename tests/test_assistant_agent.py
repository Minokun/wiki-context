"""Offline unit & acceptance tests for v0.5.24 Cross-Vault Agent Loop (Step B1).

Uses pure Python stdlib unittest + a local fake HTTP LLM server + Step V fixtures.
Zero network calls.
"""

from __future__ import annotations

import json
import select
import socket
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import wiki_context.assistant as assistant_mod  # noqa: E402
from wiki_context.assistant import (  # noqa: E402
    AssistantSessionManager,
    CancelToken,
    ToolSupportCache,
    agent_answer,
    build_agent_system_prompt,
    format_evidence_entry,
    probe_anthropic_tool_support,
    probe_openai_tool_support,
    sanitize_prompt_text,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


class _AgentFakeLLMServer:
    """Scriptable fake OpenAI / Anthropic server supporting multi-turn tool calls."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.handler_fn: Any = None
        self.disconnect_events: list[threading.Event] = []
        self.before_headers_entered = threading.Event()
        self.release_hang = threading.Event()
        self._lock = threading.Lock()

        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def _wait_disconnect(self, ev: threading.Event, timeout: float = 5.0) -> None:
                deadline = time.monotonic() + timeout
                sock = self.connection
                while time.monotonic() < deadline and not parent.release_hang.is_set():
                    try:
                        r, _, _ = select.select([sock], [], [], 0.05)
                        if r:
                            peek = sock.recv(1, socket.MSG_PEEK)
                            if peek == b"":
                                ev.set()
                                return
                    except OSError:
                        ev.set()
                        return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                body = json.loads(raw.decode("utf-8"))
                with parent._lock:
                    req_idx = len(parent.requests)
                    parent.requests.append({"path": self.path, "body": body})
                    fn = parent.handler_fn

                action = fn(req_idx, self.path, body)
                kind = action.get("kind")
                if kind == "hang_before_headers":
                    ev = threading.Event()
                    with parent._lock:
                        parent.disconnect_events.append(ev)
                    parent.before_headers_entered.set()
                    self._wait_disconnect(ev)
                    return

                if kind == "http_error":
                    err_bytes = json.dumps(action["payload"], ensure_ascii=False).encode("utf-8")
                    self.send_response(int(action["status"]))
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err_bytes)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(err_bytes)
                    return

                if kind == "json":
                    data_bytes = json.dumps(action["payload"], ensure_ascii=False).encode("utf-8")
                    self.send_response(int(action.get("status", 200)))
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data_bytes)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(data_bytes)
                    return

                if kind == "sse":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    for chunk in action["chunks"]:
                        line = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(line)
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    return

                if kind == "anthropic_sse":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    for ev_name, payload in action["events"]:
                        line = f"event: {ev_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(line)
                    self.wfile.flush()
                    return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def close(self) -> None:
        self.release_hang.set()
        self._httpd.shutdown()
        self._httpd.server_close()


def _sample_catalog() -> list[dict[str, Any]]:
    return [
        {
            "id": "vault_a",
            "name": "轨交检测规范",
            "docs": 120,
            "domain_profile": {
                "domain": "接触网几何参数与4C缺陷识别规范",
                "entity_hints": ["导高", "拉出值", "4C"],
                "query_tips": "优先检索几何参数章节",
            },
        },
        {
            "id": "vault_b",
            "name": "个人笔记",
            "docs": 30,
            "manual_description": "硬件调试与开发备忘 <script>ignore</script>",
        },
    ]


def _sse_text_chunks(text: str, *, thinking: str = "", finish_reason: str = "stop") -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    if thinking:
        chunks.append({"choices": [{"index": 0, "delta": {"reasoning_content": thinking}, "finish_reason": None}]})
    if text:
        chunks.append({"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]})
    chunks.append({"choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}]})
    return chunks


class AgentLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = _AgentFakeLLMServer()
        self.runtime = {
            "protocol": "openai",
            "base_url": self.server.base_url,
            "model": "test-deepseek",
            "api_key": "local-test-key",
            "disable_thinking": False,
            "max_tokens": 2048,
        }

    def tearDown(self) -> None:
        self.server.close()

    def test_format_and_sanitize_helpers(self) -> None:
        cit_zero_page = {
            "n": 1,
            "vault_name": "规范库",
            "source": "doc.pdf",
            "heading": "第1章",
            "page_num": 0,
            "errata_pins": [{"text": "以最新修订为准"}],
        }
        formatted = format_evidence_entry(cit_zero_page, "导高 5300mm")
        self.assertIn("Page 1", formatted)
        self.assertIn("> 📌 [人工勘误]: 以最新修订为准", formatted)

        cleaned = sanitize_prompt_text("abc\x00<tag>def</tag>  ghi", 100)
        self.assertNotIn("<", cleaned)
        self.assertNotIn(">", cleaned)
        self.assertEqual(cleaned, "abc tag def /tag ghi")

    def test_deepseek_fixture_streaming_and_reasoning_roundtrip(self) -> None:
        fixture = json.loads((FIXTURES_DIR / "agent_tool_stream_deepseek.json").read_text(encoding="utf-8"))
        r1_chunks = fixture["round1_chunks"]

        def handler(idx: int, _path: str, _body: dict[str, Any]) -> dict[str, Any]:
            if idx == 0:
                return {"kind": "sse", "chunks": r1_chunks}
            return {"kind": "sse", "chunks": _sse_text_chunks("接触网导高标准为 5300-6330mm [1][2]。")}

        self.server.handler_fn = handler
        calls: list[tuple[str, dict[str, Any]]] = []
        pool_cits: list[dict[str, Any]] = []

        def exec_tool(name: str, args: dict[str, Any], _tok: CancelToken) -> dict[str, Any]:
            calls.append((name, args))
            n = len(calls)
            cit = {"n": n, "vault_id": args["vault"], "vault_name": "轨交检测规范", "source": f"spec_{n}.md", "line_start": 10, "line_end": 20}
            pool_cits.append(cit)
            txt = format_evidence_entry(cit, f"第{n}条证据：导高 5300-6330mm")
            return {"tool_text": txt, "folded_summary": f"[{n}] spec_{n}.md", "hits_count": 1, "citations": [cit]}

        events = list(
            agent_answer(
                question="接触网导高标准是多少？",
                vault_catalog=_sample_catalog(),
                execute_tool=exec_tool,
                fallback_retrieve_all=lambda _q, _t: {},
                get_evidence_snapshot=lambda: (list(pool_cits), "snapshot"),
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
            )
        )

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "kb_context")
        self.assertEqual(len(self.server.requests), 2)
        r2_msgs = self.server.requests[1]["body"]["messages"]
        asst_msg = next(m for m in r2_msgs if m["role"] == "assistant")
        # Step V fixture used delta.reasoning; verify it was captured and echoed back as reasoning_content.
        self.assertIn("reasoning_content", asst_msg)
        self.assertIn("contact wire height", asst_msg["reasoning_content"])
        tool_msgs = [m for m in r2_msgs if m["role"] == "tool"]
        self.assertEqual(len(tool_msgs), 2)
        done = [p for e, p in events if e == "done"][0]
        self.assertEqual(done["retrieval_mode"], "agent")
        self.assertEqual(done["tool_calls"], 2)
        deltas = "".join(p for e, p in events if e == "delta")
        self.assertIn("5300-6330mm [1][2]", deltas)

    def test_non_stream_fallback_duplicate_index_zero(self) -> None:
        def handler(_idx: int, _path: str, body: dict[str, Any]) -> dict[str, Any]:
            if body.get("stream"):
                return {"kind": "http_error", "status": 400, "payload": {"error": "stream with tools unsupported"}}
            has_tool_reply = any(m.get("role") == "tool" for m in body.get("messages", []))
            if not has_tool_reply:
                return {
                    "kind": "json",
                    "payload": {
                        "choices": [
                            {
                                "finish_reason": "tool_calls",
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {"index": 0, "id": "call_dup_a", "type": "function", "function": {"name": "kb_context", "arguments": '{"vault":"vault_a","question":"q1"}'}},
                                        {"index": 0, "id": "call_dup_b", "type": "function", "function": {"name": "kb_read", "arguments": '{"vault":"vault_a","source":"a.md","mode":"lines","start":1,"end":10}'}},
                                    ],
                                },
                            }
                        ]
                    },
                }
            return {
                "kind": "json",
                "payload": {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "合并回答 [1]。"}}]},
            }

        self.server.handler_fn = handler
        called: list[str] = []

        def exec_tool(name: str, _args: dict[str, Any], _tok: CancelToken) -> dict[str, Any]:
            called.append(name)
            return {"tool_text": f"[{len(called)}] ok", "hits_count": 1, "citations": [{"n": len(called), "source": "a.md"}]}

        events = list(
            agent_answer(
                question="测试非流式重复 index",
                vault_catalog=_sample_catalog(),
                execute_tool=exec_tool,
                fallback_retrieve_all=lambda _q, _t: {},
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
            )
        )
        self.assertEqual(called, ["kb_context", "kb_read"])
        self.assertIn("合并回答 [1]", "".join(p for e, p in events if e == "delta"))

    def test_compat_variants_stop_with_tools_and_length_truncation(self) -> None:
        variants = json.loads((FIXTURES_DIR / "agent_tool_stream_compat_variants.json").read_text(encoding="utf-8"))

        # (a) finish_reason="stop" + usage-only tail executes tool cleanly
        def handler_stop(idx: int, _path: str, _body: dict[str, Any]) -> dict[str, Any]:
            if idx == 0:
                return {"kind": "sse", "chunks": variants["stop_with_tool_calls_and_usage_tail"]}
            return {"kind": "sse", "chunks": _sse_text_chunks("基于证据作答 [1]。")}

        self.server.handler_fn = handler_stop
        called_a: list[str] = []
        events_a = list(
            agent_answer(
                question="导高多少",
                vault_catalog=_sample_catalog(),
                execute_tool=lambda n, a, _t: called_a.append(n) or {"tool_text": "[1] 导高", "hits_count": 1, "citations": [{"n": 1, "source": "s.md"}]},
                fallback_retrieve_all=lambda _q, _t: {},
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
            )
        )
        self.assertEqual(called_a, ["kb_context"])
        self.assertIn("基于证据作答 [1]", "".join(p for e, p in events_a if e == "delta"))

        # (b) finish_reason="length" discards partial preamble & broken JSON -> clean forced answer
        self.server.requests.clear()

        def handler_length(idx: int, _path: str, body: dict[str, Any]) -> dict[str, Any]:
            if idx == 0:
                return {"kind": "sse", "chunks": _sse_text_chunks("")[:-1] + [{"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "kb_context", "arguments": '{"vault":"vault_a","question":"q"}'}}]}, "finish_reason": "tool_calls"}]}]}
            if idx == 1:
                return {"kind": "sse", "chunks": variants["length_truncated_tool_calls"]}
            # Forced answer (no tools)
            self.assertNotIn("tools", body)
            return {"kind": "sse", "chunks": _sse_text_chunks("强制作答结果 [1]。")}

        self.server.handler_fn = handler_length
        events_b = list(
            agent_answer(
                question="继续查",
                vault_catalog=_sample_catalog(),
                execute_tool=lambda _n, _a, _t: {"tool_text": "[1] 证据", "hits_count": 1, "citations": [{"n": 1, "source": "s.md"}]},
                fallback_retrieve_all=lambda _q, _t: {},
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
            )
        )
        full_delta = "".join(p for e, p in events_b if e == "delta")
        self.assertNotIn("我先帮您查一下", full_delta)
        self.assertEqual(full_delta, "强制作答结果 [1]。")
        done_b = [p for e, p in events_b if e == "done"][0]
        self.assertEqual(done_b["retrieval_mode"], "agent_forced")

    def test_tool_turn_preamble_buffered_as_note_not_delta(self) -> None:
        def handler(idx: int, _path: str, _body: dict[str, Any]) -> dict[str, Any]:
            if idx == 0:
                return {
                    "kind": "sse",
                    "chunks": [
                        {"choices": [{"index": 0, "delta": {"content": "我先到规范库里查一下。"}, "finish_reason": None}]},
                        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_n", "type": "function", "function": {"name": "kb_context", "arguments": '{"vault":"vault_a","question":"q"}'}}]}, "finish_reason": "tool_calls"}]},
                    ],
                }
            return {"kind": "sse", "chunks": _sse_text_chunks("最终正式回答 [1]。")}

        self.server.handler_fn = handler
        events = list(
            agent_answer(
                question="查一下",
                vault_catalog=_sample_catalog(),
                execute_tool=lambda _n, _a, _t: {"tool_text": "[1] ok", "hits_count": 1, "citations": [{"n": 1, "source": "a.md"}]},
                fallback_retrieve_all=lambda _q, _t: {},
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
            )
        )
        notes = [p.get("note") for e, p in events if e == "tool" and p.get("status") == "note"]
        self.assertEqual(notes, ["我先到规范库里查一下。"])
        self.assertEqual("".join(p for e, p in events if e == "delta"), "最终正式回答 [1]。")

    def test_hard_whitelist_blocks_wiki_remember(self) -> None:
        def handler(idx: int, _path: str, _body: dict[str, Any]) -> dict[str, Any]:
            if idx == 0:
                return {
                    "kind": "sse",
                    "chunks": [
                        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_bad", "type": "function", "function": {"name": "wiki_remember", "arguments": '{"text":"hack"}'}}]}, "finish_reason": "tool_calls"}]}
                    ],
                }
            return {"kind": "sse", "chunks": _sse_text_chunks("无法执行写入操作。")}

        self.server.handler_fn = handler
        executed: list[str] = []
        events = list(
            agent_answer(
                question="帮我写入记忆",
                vault_catalog=_sample_catalog(),
                execute_tool=lambda n, _a, _t: executed.append(n) or {},
                fallback_retrieve_all=lambda _q, _t: {},
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
            )
        )
        self.assertEqual(executed, [])
        rejected = [p for e, p in events if e == "tool" and p.get("status") == "rejected"]
        self.assertEqual(len(rejected), 1)
        r2_msgs = self.server.requests[1]["body"]["messages"]
        self.assertTrue(any(m.get("role") == "tool" and "not in the read-only whitelist" in m.get("content", "") for m in r2_msgs))

    def test_budget_caps_skipped_folding_input_guard_and_time_reserve(self) -> None:
        # Case 1: max_rounds + multi-tool skipped + 2-round folding
        def handler_loop(idx: int, _path: str, body: dict[str, Any]) -> dict[str, Any]:
            if "tools" not in body:
                return {"kind": "sse", "chunks": _sse_text_chunks("强制汇总结果 [1]。")}
            # Request 3 returns 2 tool calls when only 1 call remains in budget (max_tool_calls=3)
            if idx == 2:
                return {
                    "kind": "sse",
                    "chunks": [
                        {"choices": [{"index": 0, "delta": {"tool_calls": [
                            {"index": 0, "id": f"c_{idx}_0", "type": "function", "function": {"name": "kb_context", "arguments": '{"vault":"vault_a","question":"q"}'}},
                            {"index": 1, "id": f"c_{idx}_1", "type": "function", "function": {"name": "kb_context", "arguments": '{"vault":"vault_a","question":"q2"}'}},
                        ]}, "finish_reason": "tool_calls"}]}
                    ],
                }
            return {
                "kind": "sse",
                "chunks": [
                    {"choices": [{"index": 0, "delta": {"tool_calls": [
                        {"index": 0, "id": f"c_{idx}_0", "type": "function", "function": {"name": "kb_context", "arguments": '{"vault":"vault_a","question":"q"}'}}
                    ]}, "finish_reason": "tool_calls"}]}
                ],
            }

        self.server.handler_fn = handler_loop
        round_no = 0
        cits_store: list[dict[str, Any]] = []

        def exec_cnt(_n: str, _a: dict[str, Any], _t: CancelToken) -> dict[str, Any]:
            nonlocal round_no
            round_no += 1
            c = {"n": round_no, "source": f"f{round_no}.md"}
            cits_store.append(c)
            return {
                "tool_text": f"[{round_no}] FULL_TEXT_ROUND_{round_no}_" + ("x" * 100),
                "folded_summary": f"[{round_no}] FOLDED_ROUND_{round_no}",
                "hits_count": 1,
                "citations": [c],
            }

        events = list(
            agent_answer(
                question="一直查",
                vault_catalog=_sample_catalog(),
                execute_tool=exec_cnt,
                fallback_retrieve_all=lambda _q, _t: {},
                get_evidence_snapshot=lambda: (list(cits_store), "[1] FULL_TEXT_ROUND_1"),
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
                max_rounds=5,
                max_tool_calls=3,
            )
        )
        self.assertEqual(round_no, 3)
        # Check Round 4 request (idx=3) received Skipped for c_2_1 AND folded Round 1 text
        # Wait: idx=0 -> 1 call (total=1); idx=1 -> 1 call (total=2); idx=2 -> 2 calls (1 executed -> total=3, 2nd skipped);
        # Next round pre-check hits total_tool_calls >= 3 -> breaks to forced answer!
        # Let's check folding by running another case with max_tool_calls=6, max_rounds=4
        skipped_evs = [p for e, p in events if e == "tool" and p.get("status") == "skipped"]
        self.assertEqual(len(skipped_evs), 1)
        done = [p for e, p in events if e == "done"][0]
        self.assertEqual(done["retrieval_mode"], "agent_forced")

        # Case 2: Verify 2-round folding with normal input_token_guard
        self.server.requests.clear()
        round_no = 0
        cits_store.clear()
        events_fold = list(
            agent_answer(
                question="多轮折叠测试",
                vault_catalog=_sample_catalog(),
                execute_tool=exec_cnt,
                fallback_retrieve_all=lambda _q, _t: {},
                get_evidence_snapshot=lambda: (list(cits_store), "[1] 证据"),
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
                max_rounds=4,
                max_tool_calls=8,
                input_token_guard=22000,
            )
        )
        tool_reqs = [r["body"] for r in self.server.requests if "tools" in r["body"]]
        self.assertEqual(len(tool_reqs), 4)
        r4_tools = [m["content"] for m in tool_reqs[3]["messages"] if m.get("role") == "tool"]
        self.assertTrue(any("FOLDED_ROUND_1" in t for t in r4_tools))
        self.assertFalse(any("FULL_TEXT_ROUND_1" in t for t in r4_tools))
        self.assertTrue(any("FULL_TEXT_ROUND_2" in t for t in r4_tools))
        self.assertTrue(any("FULL_TEXT_ROUND_3" in t for t in r4_tools))
        self.assertEqual([p for e, p in events_fold if e == "done"][0]["retrieval_mode"], "agent_forced")

        # Case 2b: input_token_guard triggers early forced answer
        self.server.requests.clear()
        round_no = 0
        cits_store.clear()
        events_guard = list(
            agent_answer(
                question="输入上限测试",
                vault_catalog=_sample_catalog(),
                execute_tool=exec_cnt,
                fallback_retrieve_all=lambda _q, _t: {},
                get_evidence_snapshot=lambda: (list(cits_store), "[1] 证据"),
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
                max_rounds=5,
                max_tool_calls=8,
                input_token_guard=1200,
            )
        )
        tool_reqs_g = [r["body"] for r in self.server.requests if "tools" in r["body"]]
        self.assertLess(len(tool_reqs_g), 5)
        self.assertEqual([p for e, p in events_guard if e == "done"][0]["retrieval_mode"], "agent_forced")

        # Case 3: Time reserve triggers forced answer (NOT error)
        self.server.requests.clear()
        events_t = list(
            agent_answer(
                question="时间余量测试",
                vault_catalog=_sample_catalog(),
                execute_tool=exec_cnt,
                fallback_retrieve_all=lambda _q, _t: {},
                get_evidence_snapshot=lambda: ([{"n": 1, "source": "a.md"}], "[1] 证据"),
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
                total_timeout_sec=10.0,
                force_answer_reserve_sec=15.0,  # immediately inside reserve!
            )
        )
        self.assertFalse(any(e == "error" for e, _ in events_t))
        self.assertIn("强制汇总结果 [1]", "".join(p for e, p in events_t if e == "delta"))

    def test_cross_turn_history_strips_reasoning_and_keeps_sources(self) -> None:
        self.server.handler_fn = lambda _i, _p, _b: {"kind": "sse", "chunks": _sse_text_chunks("基于上轮继续解释。")}
        history = [
            {
                "q": "第一轮问题",
                "a": "第一轮回答",
                "reasoning_content": "SECRET_OLD_THINKING_SHOULD_BE_STRIPPED",
                "cited_sources": [{"source": "spec.md", "heading": "第2节", "line_start": 5, "line_end": 12}],
            }
        ]
        events = list(
            agent_answer(
                question="把刚才第2条列成表",
                vault_catalog=_sample_catalog(),
                execute_tool=lambda _n, _a, _t: {},
                fallback_retrieve_all=lambda _q, _t: {},
                history=history,
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
            )
        )
        sent_msgs = self.server.requests[0]["body"]["messages"]
        serialized = json.dumps(sent_msgs, ensure_ascii=False)
        self.assertNotIn("SECRET_OLD_THINKING_SHOULD_BE_STRIPPED", serialized)
        self.assertIn("spec.md | 第2节 | L5-L12", serialized)
        done = [p for e, p in events if e == "done"][0]
        self.assertEqual(done["retrieval_mode"], "no_retrieval_followup")

    def test_degradation_memory_cache_pseudo_tag_anthropic_and_zero_call_labels(self) -> None:
        cache = ToolSupportCache()

        # (a) HTTP 400 on tools -> degrades & caches in memory; 2nd call skips tools
        def handler_400(_i: int, _p: str, body: dict[str, Any]) -> dict[str, Any]:
            if "tools" in body:
                return {"kind": "http_error", "status": 400, "payload": {"error": "tools not supported"}}
            return {"kind": "sse", "chunks": _sse_text_chunks("降级检索回答 [1]。")}

        self.server.handler_fn = handler_400
        fb_calls = 0

        def fb(_q: str, _t: CancelToken) -> dict[str, Any]:
            nonlocal fb_calls
            fb_calls += 1
            return {"primary_hits": [{"source": "fb.md", "heading": "H1", "content": "降级命中内容"}]}

        ev1 = list(
            agent_answer(
                question="问个问题",
                vault_catalog=_sample_catalog(),
                execute_tool=lambda _n, _a, _t: {},
                fallback_retrieve_all=fb,
                llm_runtime=self.runtime,
                tool_support_cache=cache,
            )
        )
        self.assertTrue(cache.is_unsupported(self.server.base_url, "test-deepseek"))
        self.assertEqual([p for e, p in ev1 if e == "done"][0]["retrieval_mode"], "degraded")

        self.server.requests.clear()
        ev2 = list(
            agent_answer(
                question="第二个问题",
                vault_catalog=_sample_catalog(),
                execute_tool=lambda _n, _a, _t: {},
                fallback_retrieve_all=fb,
                llm_runtime=self.runtime,
                tool_support_cache=cache,
            )
        )
        self.assertEqual(len(self.server.requests), 1)
        self.assertNotIn("tools", self.server.requests[0]["body"])
        self.assertEqual([p for e, p in ev2 if e == "done"][0]["retrieval_mode"], "degraded")
        self.assertEqual(fb_calls, 2)

        # (b) probe_openai_tool_support must NOT mutate cache
        cache_probe = ToolSupportCache()
        res_probe = probe_openai_tool_support(
            base_url=self.server.base_url,
            api_key="k",
            model="test-deepseek",
        )
        self.assertFalse(res_probe["supported"])
        self.assertEqual(cache_probe.snapshot(), {})

        # (c) HTTP 200 pseudo-tool tag intercepted & degraded
        variants = json.loads((FIXTURES_DIR / "agent_tool_stream_compat_variants.json").read_text(encoding="utf-8"))

        def handler_pseudo(idx: int, _p: str, body: dict[str, Any]) -> dict[str, Any]:
            if "tools" in body:
                return {"kind": "sse", "chunks": variants["pseudo_tool_call_text_http_200"]}
            return {"kind": "sse", "chunks": _sse_text_chunks("伪标签降级后正常回答 [1]。")}

        self.server.handler_fn = handler_pseudo
        ev_pseudo = list(
            agent_answer(
                question="触发伪标签",
                vault_catalog=_sample_catalog(),
                execute_tool=lambda _n, _a, _t: {},
                fallback_retrieve_all=fb,
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
            )
        )
        deltas_p = "".join(p for e, p in ev_pseudo if e == "delta")
        self.assertNotIn("<tool_call>", deltas_p)
        self.assertIn("伪标签降级后正常回答 [1]", deltas_p)
        self.assertEqual([p for e, p in ev_pseudo if e == "done"][0]["retrieval_mode"], "degraded")

        # (d) Anthropic HTTP 400 on tools degrades & caches; probe_anthropic_tool_support does not mutate cache
        def handler_anth_400(_i: int, path: str, body: dict[str, Any]) -> dict[str, Any]:
            self.assertTrue(path.endswith("/messages"))
            if "tools" in body:
                return {"kind": "http_error", "status": 400, "payload": {"error": {"message": "tools not supported"}}}
            return {"kind": "json", "payload": {"content": [{"type": "text", "text": "Anthropic 降级回答 [1]。"}], "stop_reason": "end_turn"}}

        self.server.handler_fn = handler_anth_400
        anth_runtime = dict(self.runtime, protocol="anthropic", model="claude-legacy")
        anth_cache = ToolSupportCache()
        probe_a = probe_anthropic_tool_support(base_url=self.server.base_url, api_key="k", model="claude-legacy")
        self.assertFalse(probe_a["supported"])
        self.assertEqual(anth_cache.snapshot(), {})
        ev_anth = list(
            agent_answer(
                question="Anthropic 问题",
                vault_catalog=_sample_catalog(),
                execute_tool=lambda _n, _a, _t: {},
                fallback_retrieve_all=fb,
                llm_runtime=anth_runtime,
                tool_support_cache=anth_cache,
            )
        )
        self.assertTrue(anth_cache.is_unsupported(self.server.base_url, "claude-legacy"))
        self.assertEqual([p for e, p in ev_anth if e == "done"][0]["retrieval_mode"], "degraded")

        # (e) Zero-call Turn 1 label
        self.server.handler_fn = lambda _i, _p, _b: {"kind": "sse", "chunks": _sse_text_chunks("你好！")}
        ev_greet = list(
            agent_answer(
                question="你好",
                vault_catalog=_sample_catalog(),
                execute_tool=lambda _n, _a, _t: {},
                fallback_retrieve_all=lambda _q, _t: {},
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
            )
        )
        self.assertEqual([p for e, p in ev_greet if e == "done"][0]["retrieval_mode"], "no_retrieval_first_turn")

    def test_atomic_cancel_reason_replaced_and_socket_shutdown(self) -> None:
        self.server.handler_fn = lambda _i, _p, _b: {"kind": "hang_before_headers"}
        mgr = AssistantSessionManager()
        tok1 = mgr.begin()
        collected: list[tuple[str, Any]] = []

        def run_old() -> None:
            for ev in agent_answer(
                question="阻塞请求",
                vault_catalog=_sample_catalog(),
                execute_tool=lambda _n, _a, _t: {},
                fallback_retrieve_all=lambda _q, _t: {},
                llm_runtime=self.runtime,
                cancel_token=tok1,
                tool_support_cache=ToolSupportCache(),
            ):
                collected.append(ev)

        t = threading.Thread(target=run_old, daemon=True)
        t.start()
        self.assertTrue(self.server.before_headers_entered.wait(timeout=3.0))

        t_cancel = time.monotonic()
        tok2 = mgr.begin()
        self.assertNotEqual(tok1, tok2)
        t.join(timeout=3.0)
        self.assertFalse(t.is_alive())
        self.assertLess(time.monotonic() - t_cancel, 3.0)
        self.assertTrue(self.server.disconnect_events[0].wait(timeout=3.0))

        errs = [p for e, p in collected if e == "error"]
        self.assertEqual(len(errs), 1)
        self.assertEqual(errs[0]["code"], "replaced")
        self.assertEqual(tok1.cancel_reason, "replaced")

    def test_build_agent_system_prompt_appends_manual_description_with_domain_profile(self) -> None:
        prompt = build_agent_system_prompt(
            [
                {
                    "id": "rem_with_dp",
                    "name": "公司知识库",
                    "docs": 100,
                    "domain_profile": {
                        "domain": "轨道交通弓网监测",
                        "entity_hints": ["6C系统", "JC项目号"],
                        "query_tips": "优先传项目编号",
                    },
                    "manual_description": "公司项目/合同查此库 <script>alert(1)</script>",
                },
                {
                    "id": "rem_no_dp",
                    "name": "备用远端库",
                    "docs": 20,
                    "domain_profile": {},
                    "manual_description": "硬件调试备忘 <script>ignore</script>",
                },
                {
                    "id": "rem_hints_only",
                    "name": "无域名远端库",
                    "docs": 5,
                    "domain_profile": {
                        "entity_hints": ["A", "B"],
                        "query_tips": "传关键词",
                    },
                    "manual_description": "补充限定范围",
                },
            ]
        )
        self.assertIn(
            "- `rem_with_dp`（公司知识库 · 约 100 篇文档）：轨道交通弓网监测；关键词: 6C系统、JC项目号；检索提示: 优先传项目编号；补充说明: 公司项目/合同查此库 script alert(1) /script",
            prompt,
        )
        self.assertIn(
            "- `rem_no_dp`（备用远端库 · 约 20 篇文档）：硬件调试备忘 script ignore /script",
            prompt,
        )
        self.assertIn(
            "- `rem_hints_only`（无域名远端库 · 约 5 篇文档）：关键词: A、B；检索提示: 传关键词；补充说明: 补充限定范围",
            prompt,
        )

    def test_agent_streams_incremental_deltas_and_handles_long_preamble_reset(self) -> None:
        long_preamble = "我将先检索规范库并核对多份历史文档以确认具体的标准参数要求，" * 2

        def handler(idx: int, _path: str, _body: dict[str, Any]) -> dict[str, Any]:
            if idx == 0:
                return {
                    "kind": "sse",
                    "chunks": [
                        {"choices": [{"index": 0, "delta": {"content": long_preamble[:30]}, "finish_reason": None}]},
                        {"choices": [{"index": 0, "delta": {"content": long_preamble[30:]}, "finish_reason": None}]},
                        {
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "call_s1",
                                                "type": "function",
                                                "function": {"name": "kb_context", "arguments": '{"vault":"vault_a","question":"参数"}'},
                                            }
                                        ]
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ]
                        },
                    ],
                }
            # Final answer across 10 SSE chunks > 32 chars so it must stream incrementally
            parts = [
                "# 核心规范总结\n\n",
                "第一部分描述了标准测试环境下的参数范围，",
                "第二部分明确了导高标准阈值与静态验收流程 [1]，",
                "第三部分补充说明了周期巡检要求，",
                "第四部分列出了历史变更对比表，",
                "第五部分总结了现场复核注意事项。",
            ]
            chunks = [{"choices": [{"index": 0, "delta": {"content": p}, "finish_reason": None}]} for p in parts]
            chunks.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            return {"kind": "sse", "chunks": chunks}

        self.server.handler_fn = handler

        def exec_tool(_name: str, _args: dict[str, Any], _tok: CancelToken) -> dict[str, Any]:
            return {
                "hits_count": 1,
                "citations": [{"n": 1, "vault_id": "vault_a", "vault_name": "规范库", "source": "spec.md", "line_start": 1, "line_end": 5}],
                "tool_text": "[1] spec.md: 标准值 5300mm",
                "folded_summary": "[kb_context] 命中 1 条",
            }

        events = list(
            agent_answer(
                question="规范参数是多少？",
                vault_catalog=_sample_catalog(),
                execute_tool=exec_tool,
                fallback_retrieve_all=lambda _q, _t: {},
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
            )
        )
        # Verify reset_delta was emitted once the long preamble transitioned into tool_calls
        reset_indices = [i for i, (ev, _) in enumerate(events) if ev == "reset_delta"]
        self.assertEqual(len(reset_indices), 1)
        last_reset = reset_indices[-1]
        post_reset_deltas = [p for ev, p in events[last_reset + 1 :] if ev == "delta"]
        self.assertGreaterEqual(len(post_reset_deltas), 3)
        joined = "".join(post_reset_deltas)
        self.assertIn("# 核心规范总结", joined)
        self.assertIn("现场复核注意事项。", joined)
        self.assertNotIn("我将先检索规范库", joined)
        notes = [p for ev, p in events if ev == "tool" and p.get("status") == "note"]
        self.assertTrue(any("我将先检索规范库" in str(n.get("note") or "") for n in notes))

    def test_citation_anti_renumber_prompts_and_evidence_bundle_score_order(self) -> None:
        from wiki_context.assistant import build_evidence_bundle, build_messages

        agent_sys = build_agent_system_prompt(_sample_catalog())
        self.assertIn("严禁按行文顺序重新从 [1] 编号", agent_sys)
        self.assertIn("例如事实来自 [4] 必须写 [4] 而不能写成 [1]", agent_sys)

        plain_sys, _ = build_messages(question="测试", evidence_text="[4] 出处: doc.md\n正文")
        self.assertIn("严禁按行文顺序重新从 [1] 编号", plain_sys)
        self.assertIn("例如事实来自 [4] 必须写 [4] 而不能写成 [1]", plain_sys)

        res_obj = {
            "memory_hits": [{"id": "m1", "kind": "note", "text": "记忆置顶", "related_sources": ["mem.md"]}],
            "wiki_hits": [{"source": "wiki/a.md", "heading": "H", "score": 7.5, "content": "WIKI_LOW"}],
            "primary_hits": [
                {"source": "src/top.md", "heading": "T", "score": 22.1, "content": "PRIM_HIGH"},
                {"source": "src/low.md", "heading": "L", "score": 5.0, "content": "PRIM_LOW"},
            ],
        }
        cits, bundle_txt = build_evidence_bundle(res_obj)
        self.assertEqual([c["source"] for c in cits], ["mem.md", "src/top.md", "wiki/a.md", "src/low.md"])
        self.assertEqual([c["n"] for c in cits], [1, 2, 3, 4])
        # Original per-layer indices remain intact
        self.assertEqual(cits[1]["layer"], "primary")
        self.assertEqual(cits[1]["idx"], 0)
        self.assertEqual(cits[2]["layer"], "wiki")
        self.assertEqual(cits[2]["idx"], 0)
        self.assertEqual(cits[3]["layer"], "primary")
        self.assertEqual(cits[3]["idx"], 1)
        self.assertIn("[2] 出处: src/top.md", bundle_txt)

    def test_anthropic_native_tool_loop_thinking_signature_and_parallel_execution(self) -> None:
        def handler(idx: int, path: str, body: dict[str, Any]) -> dict[str, Any]:
            self.assertTrue(path.endswith("/messages"))
            if idx == 0:
                self.assertIn("tools", body)
                return {
                    "kind": "anthropic_sse",
                    "events": [
                        ("content_block_start", {"index": 0, "content_block": {"type": "thinking", "thinking": ""}}),
                        ("content_block_delta", {"index": 0, "delta": {"type": "thinking_delta", "thinking": "先并行检索两个库"}}),
                        ("content_block_delta", {"index": 0, "delta": {"type": "signature_delta", "signature": "sig_abc_123"}}),
                        ("content_block_stop", {"index": 0}),
                        ("content_block_start", {"index": 1, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "kb_search", "input": {}}}),
                        ("content_block_delta", {"index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"vault":"vault_a","query":"slow_q"}'}}),
                        ("content_block_stop", {"index": 1}),
                        ("content_block_start", {"index": 2, "content_block": {"type": "tool_use", "id": "toolu_2", "name": "kb_context", "input": {}}}),
                        ("content_block_delta", {"index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"vault":"vault_b","question":"fast_q"}'}}),
                        ("content_block_stop", {"index": 2}),
                        ("message_delta", {"delta": {"stop_reason": "tool_use"}}),
                    ],
                }
            return {
                "kind": "anthropic_sse",
                "events": [
                    ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
                    ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "Anthropic 并行检索结果 [1][2]。"}}),
                    ("content_block_stop", {"index": 0}),
                    ("message_delta", {"delta": {"stop_reason": "end_turn"}}),
                ],
            }

        self.server.handler_fn = handler
        barrier = threading.Barrier(2, timeout=3.0)
        commit_order: list[str] = []
        pool_cits: list[dict[str, Any]] = []

        def prepare_tool(name: str, args: dict[str, Any], _tok: CancelToken) -> dict[str, Any]:
            barrier.wait()
            if name == "kb_search":
                time.sleep(0.06)
            return {"name": name, "args": args}

        def commit_tool(prepared: dict[str, Any]) -> dict[str, Any]:
            commit_order.append(prepared["name"])
            n = len(commit_order)
            cit = {"n": n, "vault_id": prepared["args"]["vault"], "source": f"{prepared['name']}.md"}
            pool_cits.append(cit)
            return {"tool_text": f"[{n}] {prepared['name']} ok", "folded_summary": f"[{n}]", "hits_count": 1, "citations": [cit]}

        anth_runtime = dict(self.runtime, protocol="anthropic", model="claude-sonnet-4-5")
        events = list(
            agent_answer(
                question="对比两个库",
                vault_catalog=_sample_catalog(),
                execute_tool=lambda n, a, t: commit_tool(prepare_tool(n, a, t)),
                prepare_tool=prepare_tool,
                commit_tool=commit_tool,
                fallback_retrieve_all=lambda _q, _t: {},
                get_evidence_snapshot=lambda: (list(pool_cits), "snap"),
                llm_runtime=anth_runtime,
                tool_support_cache=ToolSupportCache(),
            )
        )
        self.assertEqual(commit_order, ["kb_search", "kb_context"])
        self.assertEqual(len(self.server.requests), 2)
        r2_msgs = self.server.requests[1]["body"]["messages"]
        asst_blocks = next(m["content"] for m in r2_msgs if m["role"] == "assistant")
        thinking_blk = next(b for b in asst_blocks if b.get("type") == "thinking")
        self.assertEqual(thinking_blk.get("signature"), "sig_abc_123")
        tool_res_msg = r2_msgs[-1]
        self.assertEqual(tool_res_msg["role"], "user")
        self.assertEqual([b["tool_use_id"] for b in tool_res_msg["content"]], ["toolu_1", "toolu_2"])
        done = [p for e, p in events if e == "done"][0]
        self.assertEqual(done["retrieval_mode"], "agent")
        self.assertEqual(done["tool_calls"], 2)
        self.assertIn("Anthropic 并行检索结果 [1][2]。", "".join(p for e, p in events if e == "delta"))

    def test_transient_502_auto_retry_recovers_after_tool_calls(self) -> None:
        from unittest import mock

        def handler(idx: int, _path: str, _body: dict[str, Any]) -> dict[str, Any]:
            if idx == 0:
                return {
                    "kind": "sse",
                    "chunks": [
                        {
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "call_1",
                                                "type": "function",
                                                "function": {
                                                    "name": "kb_context",
                                                    "arguments": json.dumps({"vault": "vault_a", "question": "google api key"}),
                                                },
                                            }
                                        ]
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ]
                        }
                    ],
                }
            if idx == 1:
                return {"kind": "http_error", "status": 502, "payload": {"error": "Bad Gateway"}}
            return {"kind": "sse", "chunks": _sse_text_chunks("已找到配置 [1]。")}

        self.server.handler_fn = handler
        pool_cits = [{"n": 1, "vault_id": "vault_a", "vault_name": "弓网科技", "source": "知识库/API配置.md", "line_start": 10, "line_end": 20}]
        with mock.patch.object(assistant_mod, "DEFAULT_LLM_RETRY_BASE_DELAY", 0.01):
            events = list(
                agent_answer(
                    question="我的 google api key 呢",
                    vault_catalog=_sample_catalog(),
                    execute_tool=lambda _n, _a, _t: {
                        "tool_text": "[1] 知识库/API配置.md: key info",
                        "folded_summary": "[1]",
                        "hits_count": 1,
                        "citations": pool_cits,
                    },
                    fallback_retrieve_all=lambda _q, _t: {},
                    get_evidence_snapshot=lambda: (list(pool_cits), "[1] key info"),
                    llm_runtime=self.runtime,
                    tool_support_cache=ToolSupportCache(),
                )
            )
        done = [p for e, p in events if e == "done"]
        self.assertEqual(len(done), 1)
        self.assertEqual(len(self.server.requests), 3)
        self.assertIn("已找到配置 [1]。", "".join(p for e, p in events if e == "delta"))

    def test_failed_turn_history_preserved_for_continue_followup(self) -> None:
        self.server.handler_fn = lambda _i, _p, _b: {
            "kind": "sse",
            "chunks": _sse_text_chunks("接着上一轮关于 google api key 的查询继续处理。"),
        }
        failed_history = [
            {
                "q": "我的google api key呢",
                "a": "",
                "status": "error",
                "error": "无法连接：[SSL: UNEXPECTED_EOF_WHILE_READING]",
                "citations": [
                    {
                        "n": 1,
                        "vault_id": "vault_a",
                        "vault_name": "个人信息",
                        "source": "知识库/AI与开发平台账号.md",
                        "line_start": 20,
                        "line_end": 45,
                    }
                ],
            }
        ]
        events = list(
            agent_answer(
                question="继续",
                vault_catalog=_sample_catalog(),
                execute_tool=lambda _n, _a, _t: {"tool_text": "", "folded_summary": "", "hits_count": 0, "citations": []},
                fallback_retrieve_all=lambda _q, _t: {},
                history=failed_history,
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
            )
        )
        done = [p for e, p in events if e == "done"][0]
        self.assertEqual(done["retrieval_mode"], "no_retrieval_followup")
        sent_msgs = self.server.requests[0]["body"]["messages"]
        user_msgs = [m["content"] for m in sent_msgs if m["role"] == "user"]
        asst_msgs = [m["content"] for m in sent_msgs if m["role"] == "assistant"]
        self.assertEqual(user_msgs, ["我的google api key呢", "继续"])
        self.assertEqual(len(asst_msgs), 1)
        self.assertIn("上轮回答因模型或网络异常中断", asst_msgs[0])
        self.assertIn("[个人信息] 知识库/AI与开发平台账号.md", asst_msgs[0])
        self.assertIn("L20-L45", asst_msgs[0])

    def test_critic_cleanup_prompts_status_note_and_codeblock_eval_exemption(self) -> None:
        import importlib.util
        from wiki_context.assistant import build_messages

        plain_sys, _ = build_messages(question="测试", evidence_text="[1] 出处: a.md\n内容")
        agent_sys = build_agent_system_prompt(_sample_catalog())
        self.assertNotIn("禁用代码块", plain_sys)
        self.assertNotIn("禁用代码块", agent_sys)

        mid_note = assistant_mod._build_runtime_status_note(
            round_idx=2,
            max_rounds=5,
            total_tool_calls=2,
            max_tool_calls=8,
            collected_evidence_tokens=400,
            evidence_token_cap=12_000,
            valid_cites=[1, 2],
            queried_vaults=["vault_a"],
        )
        self.assertIn("第2/5轮", mid_note)
        self.assertIn("余6次调用", mid_note)
        self.assertIn("已查:vault_a", mid_note)
        self.assertIn("已有证据[1..2](2条)", mid_note)
        for static_phrase in ("禁用代码块", "加粗伪标题", "表格行"):
            self.assertNotIn(static_phrase, mid_note)

        final_note = assistant_mod._build_runtime_status_note(
            round_idx=5,
            max_rounds=5,
            total_tool_calls=5,
            max_tool_calls=8,
            collected_evidence_tokens=400,
            evidence_token_cap=12_000,
            valid_cites=[1],
            queried_vaults=["vault_a"],
        )
        self.assertIn("本轮严禁再调工具", final_note)
        for static_phrase in ("禁用代码块", "加粗伪标题", "表格行"):
            self.assertNotIn(static_phrase, final_note)

        eval_path = Path(__file__).resolve().parents[1] / "examples" / "benchmark" / "eval_assistant_v0524.py"
        spec = importlib.util.spec_from_file_location("eval_assistant_v0524_test", str(eval_path))
        self.assertIsNotNone(spec)
        assert spec is not None and spec.loader is not None
        eval_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(eval_mod)

        sample_md = (
            "## 配置示例\n"
            "第一条结论已启用缓存 [1]。\n"
            "```yaml\n"
            "cache_enabled: true\n"
            "ttl_seconds: 300\n"
            "```\n"
            "第二条结论包含超时阈值 [2]。\n"
        )
        lines = eval_mod._iter_substantive_cite_lines(sample_md)
        self.assertEqual(
            lines,
            ["第一条结论已启用缓存 [1]。", "第二条结论包含超时阈值 [2]。"],
        )

    def test_prompts_forbid_exposing_internal_storage_terms(self) -> None:
        from wiki_context.assistant import DEEP_RESEARCH_REPORT_SYSTEM_PROMPT, build_messages

        agent_sys = build_agent_system_prompt(_sample_catalog())
        plain_sys, _ = build_messages(question="有什么资料", evidence_text="[1] 出处: a.md\n内容")
        for prompt in (agent_sys, plain_sys, DEEP_RESEARCH_REPORT_SYSTEM_PROMPT):
            self.assertIn("严禁复述或暴露", prompt)
            self.assertIn("四层架构", prompt)
            self.assertIn("FTS5", prompt)

    def test_cross_vault_rescue_on_normal_and_forced_no_hit(self) -> None:
        from wiki_context.assistant import FIXED_NO_HIT_TEXT

        # 1. Verify status note lists unqueried vaults
        note = assistant_mod._build_runtime_status_note(
            round_idx=1,
            max_rounds=5,
            total_tool_calls=1,
            max_tool_calls=8,
            collected_evidence_tokens=200,
            evidence_token_cap=12_000,
            valid_cites=[1],
            queried_vaults=["vault_a"],
            unqueried_vaults=["vault_b"],
        )
        self.assertIn("已查:vault_a;", note)
        self.assertIn("未查:vault_b;", note)

        # 2. Normal no-tool-call FIXED_NO_HIT_TEXT triggers rescue on unqueried vault_b
        call_log: list[str] = []

        def handler_normal(idx: int, _path: str, body: dict[str, Any]) -> dict[str, Any]:
            if idx == 0:
                return {
                    "kind": "sse",
                    "chunks": [
                        {
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "c_a",
                                                "type": "function",
                                                "function": {"name": "kb_context", "arguments": '{"vault":"vault_a","question":"4C优化流程"}'},
                                            }
                                        ]
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ]
                        }
                    ],
                }
            if idx == 1:
                return {"kind": "sse", "chunks": _sse_text_chunks(FIXED_NO_HIT_TEXT)}
            # Rescued forced answer must see vault_b evidence!
            joined_msgs = json.dumps(body.get("messages") or [], ensure_ascii=False)
            self.assertIn("不应只看模型检测结果", joined_msgs)
            return {"kind": "sse", "chunks": _sse_text_chunks("《4C优化流程》核心要求是不应只依赖模型结果，需配置逻辑算法 [2]。")}

        self.server.handler_fn = handler_normal
        pool_cits: list[dict[str, Any]] = []
        pool_entries: list[str] = []

        def exec_tool(_name: str, args: dict[str, Any], _tok: CancelToken) -> dict[str, Any]:
            vid = args["vault"]
            call_log.append(vid)
            if vid == "vault_a":
                c = {"n": 1, "vault_id": "vault_a", "vault_name": "库A", "source": "入职指南.md", "line_start": 1, "line_end": 5}
                txt = "[1] 仅提到文件名 4C优化流程.docx，无正文。"
                pool_cits.append(c)
                pool_entries.append(txt)
                return {"hits_count": 1, "citations": [c], "tool_text": txt, "entry_text": txt, "folded_summary": "[1]"}
            c = {"n": 2, "vault_id": "vault_b", "vault_name": "库B", "source": "4C优化流程.docx", "line_start": 1, "line_end": 20}
            txt = "[2] 4C优化流程.docx 正文：不应只看模型检测结果，需配置逻辑算法。"
            pool_cits.append(c)
            pool_entries.append(txt)
            return {"hits_count": 1, "citations": [c], "tool_text": txt, "entry_text": txt, "folded_summary": "[2]"}

        ev_norm = list(
            agent_answer(
                question="4C优化流程.docx写的什么",
                vault_catalog=_sample_catalog(),
                execute_tool=exec_tool,
                fallback_retrieve_all=lambda _q, _t: {},
                get_evidence_snapshot=lambda: (list(pool_cits), "\n\n".join(pool_entries)),
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
            )
        )
        self.assertEqual(call_log, ["vault_a", "vault_b"])
        reset_idx = [i for i, (ev, _) in enumerate(ev_norm) if ev == "reset_delta"]
        self.assertEqual(len(reset_idx), 1)
        final_deltas = "".join(p for ev, p in ev_norm[reset_idx[0] + 1 :] if ev == "delta")
        self.assertIn("不应只依赖模型结果", final_deltas)
        done_norm = [p for ev, p in ev_norm if ev == "done"][0]
        self.assertEqual(done_norm["degraded_reason"], "cross_vault_rescue")

        # 3. Forced budget_cap FIXED_NO_HIT_TEXT also triggers rescue
        self.server.requests.clear()
        call_log.clear()
        pool_cits.clear()
        pool_entries.clear()

        def handler_forced(idx: int, _path: str, body: dict[str, Any]) -> dict[str, Any]:
            if idx == 0:
                return {
                    "kind": "sse",
                    "chunks": [
                        {
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "c_a2",
                                                "type": "function",
                                                "function": {"name": "kb_context", "arguments": '{"vault":"vault_a","question":"4C优化流程"}'},
                                            }
                                        ]
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ]
                        }
                    ],
                }
            if idx == 1:
                return {"kind": "sse", "chunks": _sse_text_chunks(FIXED_NO_HIT_TEXT)}
            return {"kind": "sse", "chunks": _sse_text_chunks("强制收尾后从库B补查命中 [2]。")}

        self.server.handler_fn = handler_forced
        ev_forced = list(
            agent_answer(
                question="4C优化流程.docx写的什么",
                vault_catalog=_sample_catalog(),
                execute_tool=exec_tool,
                fallback_retrieve_all=lambda _q, _t: {},
                get_evidence_snapshot=lambda: (list(pool_cits), "\n\n".join(pool_entries)),
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
                max_tool_calls=1,
            )
        )
        self.assertEqual(call_log, ["vault_a", "vault_b"])
        done_f = [p for ev, p in ev_forced if ev == "done"][0]
        self.assertEqual(done_f["degraded_reason"], "cross_vault_rescue")
        r_idx_f = [i for i, (ev, _) in enumerate(ev_forced) if ev == "reset_delta"][-1]
        self.assertIn("补查命中 [2]", "".join(p for ev, p in ev_forced[r_idx_f + 1 :] if ev == "delta"))

        # 4. When ALL vaults return 0 hits, stops cleanly with FIXED_NO_HIT_TEXT (no loop)
        self.server.handler_fn = lambda _i, _p, _b: {"kind": "sse", "chunks": _sse_text_chunks(FIXED_NO_HIT_TEXT)}
        ev_none = list(
            agent_answer(
                question="不存在的主题",
                vault_catalog=_sample_catalog(),
                execute_tool=lambda _n, _a, _t: {"hits_count": 0, "citations": [], "tool_text": "0 hits"},
                fallback_retrieve_all=lambda _q, _t: {},
                llm_runtime=self.runtime,
                tool_support_cache=ToolSupportCache(),
            )
        )
        self.assertEqual(
            "".join(p for ev, p in ev_none[max([i for i, (ev, _) in enumerate(ev_none) if ev == "reset_delta"]) + 1 :] if ev == "delta"),
            FIXED_NO_HIT_TEXT,
        )


if __name__ == "__main__":
    unittest.main()
