"""Offline unit & acceptance tests for Step B2: EvidencePool, AgentToolExecutor,
Markdown fallback parser, cross-sensitive-pool isolation, and dual-side telemetry/audit redaction.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.assistant import CancelToken, ToolSupportCache, agent_answer  # noqa: E402
from wiki_context.assistant_tools import (  # noqa: E402
    KB_READ_LINES_MAX_CHARS,
    KB_READ_OUTLINE_MAX_CHARS,
    KB_READ_OUTLINE_MAX_SECTIONS,
    AgentToolExecutor,
    EvidencePool,
    parse_context_markdown_fallback,
    truncate_read_lines,
    truncate_read_outline,
    validate_sensitive_pool_selection,
)
from wiki_context.mcp_server import KBService, Principal  # noqa: E402
from wiki_context.telemetry import TelemetryStore  # noqa: E402


class _MiniLLMServer:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.handler_fn: Any = None
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                idx = len(parent.requests)
                parent.requests.append(body)
                chunks = parent.handler_fn(idx, body)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Connection", "close")
                self.end_headers()
                for ch in chunks:
                    self.wfile.write(f"data: {json.dumps(ch, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class AssistantToolsTests(unittest.TestCase):
    def test_cross_sensitive_pool_validation(self) -> None:
        local_norm = {"id": "wiki", "kind": "local", "sensitive": False}
        local_sens = {"id": "priv", "kind": "local", "sensitive": True}
        rem_norm = {"id": "corp", "kind": "remote", "sensitive": False, "llm_egress": "allow"}
        rem_only_local = {"id": "rem_priv", "kind": "remote", "sensitive": False, "llm_egress": "only_local"}
        rem_sens = {"id": "rem_sens", "kind": "remote", "sensitive": True, "llm_egress": "only_local"}

        # 1. Local sensitive + any remote -> 403
        r1 = validate_sensitive_pool_selection([local_sens, rem_norm])
        self.assertFalse(r1["allowed"])
        self.assertEqual(r1["code"], 403)

        r1b = validate_sensitive_pool_selection([local_sens, rem_only_local])
        self.assertFalse(r1b["allowed"])
        self.assertEqual(r1b["code"], 403)

        # 2. Remote only_local/sensitive + another remote -> 403
        r2 = validate_sensitive_pool_selection([rem_only_local, rem_norm])
        self.assertFalse(r2["allowed"])
        self.assertEqual(r2["code"], 403)

        r2b = validate_sensitive_pool_selection([rem_sens, rem_only_local])
        self.assertFalse(r2b["allowed"])
        self.assertEqual(r2b["code"], 403)

        # 3. Remote only_local + local non-sensitive -> allowed & force_omit_query
        r3 = validate_sensitive_pool_selection([rem_only_local, local_norm])
        self.assertTrue(r3["allowed"])
        self.assertTrue(r3["session_is_sensitive"])
        self.assertTrue(r3["force_omit_query"])

        # 4. Local sensitive + local non-sensitive -> allowed & force_omit_query
        r4 = validate_sensitive_pool_selection([local_sens, local_norm])
        self.assertTrue(r4["allowed"])
        self.assertTrue(r4["force_omit_query"])

        # 5. Normal local + normal remote -> allowed & force_omit_query=False
        r5 = validate_sensitive_pool_selection([local_norm, rem_norm])
        self.assertTrue(r5["allowed"])
        self.assertFalse(r5["session_is_sensitive"])
        self.assertFalse(r5["force_omit_query"])

    def test_evidence_pool_dedup_zero_page_and_safe_interval_merge(self) -> None:
        pool = EvidencePool()

        # Same filename across two vaults keeps distinct citations
        res_a = {
            "memory_hits": [{"id": "mem-1", "kind": "decision", "text": "使用 5300mm 下限", "related_sources": ["README.md"]}],
            "primary_hits": [
                {"source": "README.md", "heading": "概述", "line_start": 10, "line_end": 20, "content": "WINDOWED_SNIPPET_A", "errata_pins": [{"id": "e1", "text": "勘误A"}]},
                {"source": "manual.pdf", "heading": "封面", "page_num": 0, "content": "第1页封面参数"},
                {"source": "notes.md", "heading": "H1", "content": "无行号片段"},
            ],
        }
        res_b = {
            "primary_hits": [
                {"source": "README.md", "heading": "概述", "line_start": 10, "line_end": 20, "content": "VAULT_B_README"},
            ]
        }
        pool.add_context_result("v_a", "库A", res_a)
        pool.add_context_result("v_b", "库B", res_b)

        # Duplicate memory note_id, duplicate page_num=0, duplicate no-loc heading
        pool.add_context_result(
            "v_a",
            "库A",
            {
                "memory_hits": [{"id": "mem-1", "kind": "decision", "text": "重复记忆"}],
                "primary_hits": [
                    {"source": "manual.pdf", "heading": "封面", "page_num": 0, "content": "第1页封面参数重复"},
                    {"source": "notes.md", "heading": "H1", "content": "无行号重复"},
                ],
            },
        )
        cits, _ = pool.snapshot()
        self.assertEqual(len(cits), 5)
        pdf_cit = next(c for c in cits if c["source"] == "manual.pdf")
        self.assertEqual(pdf_cit["page_num"], 0)

        # Partial overlapping raw read (L15-L40): expands [10, 40] WITHOUT overwriting windowed snippet
        cit_partial, merged_p = pool.add_read_result(
            vault_id="v_a",
            vault_name="库A",
            source="README.md",
            line_start=15,
            line_end=40,
            page_num=None,
            text="PARTIAL_RAW_15_40",
        )
        self.assertTrue(merged_p)
        self.assertEqual(cit_partial["line_start"], 10)
        self.assertEqual(cit_partial["line_end"], 40)
        self.assertEqual(cit_partial["snippet"], "WINDOWED_SNIPPET_A")

        # Full covering raw read (L5-L50): expands [5, 50] AND replaces snippet cleanly
        cit_full, merged_f = pool.add_read_result(
            vault_id="v_a",
            vault_name="库A",
            source="README.md",
            line_start=5,
            line_end=50,
            page_num=None,
            text="FULL_RAW_5_50",
        )
        self.assertTrue(merged_f)
        self.assertEqual(cit_full["n"], cit_partial["n"])
        self.assertEqual(cit_full["line_start"], 5)
        self.assertEqual(cit_full["line_end"], 50)
        self.assertEqual(cit_full["snippet"], "FULL_RAW_5_50")

    def test_markdown_fallback_parser_reverse_strip_and_memory_blocks(self) -> None:
        md = """## 一、 知识库编译导读
### [W1] 知识库/导高汇总.md § 导高与拉出值 (L12-L28) [freshness:fresh]
> 📌 [知识页勘误/变更通知 mem-e1 by admin]: 站场导高按 5700mm 执行
汇总正文内容。

## 二、 一手史料原文证据
### [S1] 史料/规范 | A.md | 第3节 (补充) | 参数 | L10-L25 (本节 L1-L80) [Wiki关联溯源] [引用关联:wikilink] | 继续深读: wiki_read(source="史料/规范 | A.md", start=26, end=60)
> 📄 文档头信息 (摘自本文 L1-L5): 2025版
> 📌 [原件勘误/变更通知 mem-e2 by wxk]: 第2条已修订
规范正文第1段。

### [S2] 史料/手册.pdf | Page 1 | Read more: wiki_read(source="史料/手册.pdf", page_num=1)
手册第1页正文。

## 附加、 领域实战经验与工作记忆
- **[mem-note-9 | decision by wxk]** (refs: 史料/规范 | A.md): 现场调试优先检查摄像头曝光 *(why: 历史经验)*
"""
        parsed = parse_context_markdown_fallback(md)
        self.assertEqual(len(parsed["wiki_hits"]), 1)
        self.assertEqual(parsed["wiki_hits"][0]["source"], "知识库/导高汇总.md")
        self.assertEqual(parsed["wiki_hits"][0]["line_start"], 12)
        self.assertEqual(parsed["wiki_hits"][0]["line_end"], 28)
        self.assertEqual(parsed["wiki_hits"][0]["errata_pins"][0]["text"], "站场导高按 5700mm 执行")

        self.assertEqual(len(parsed["primary_hits"]), 2)
        s1 = parsed["primary_hits"][0]
        self.assertEqual(s1["source"], "史料/规范")
        self.assertEqual(s1["heading"], "A.md | 第3节 (补充) | 参数")
        self.assertEqual(s1["line_start"], 10)
        self.assertEqual(s1["line_end"], 25)
        self.assertEqual(s1["errata_pins"][0]["text"], "第2条已修订")
        self.assertEqual(s1["content"], "规范正文第1段。")

        s2 = parsed["primary_hits"][1]
        self.assertEqual(s2["source"], "史料/手册.pdf")
        self.assertEqual(s2["page_num"], 0)

        self.assertEqual(len(parsed["memory_hits"]), 1)
        self.assertEqual(parsed["memory_hits"][0]["id"], "mem-note-9")
        self.assertEqual(parsed["memory_hits"][0]["kind"], "decision")

    def test_tool_executor_whitelist_auth_outline_truncation_errata_and_remote_fallback(self) -> None:
        pool = EvidencePool()
        called: list[str] = []

        def local_ctx(vid: str, q: str, ft: list[str] | None, max_tok: int) -> dict[str, Any]:
            called.append(f"local_ctx:{vid}")
            return {
                "primary_hits": [{"source": "doc.md", "heading": "H1", "line_start": 10, "line_end": 18, "content": "局部命中"}]
            }

        def remote_ctx(vid: str, q: str, ft: list[str] | None, max_tok: int, omit_q: bool, _tok: CancelToken) -> dict[str, Any]:
            called.append(f"remote_ctx:{vid}:{omit_q}")
            if vid == "rem_fail":
                raise RuntimeError("远端超时")
            return {
                "context_markdown": '### [S1] remote/a.md | 标题 | L1-L10\n> 📌 [原件勘误/变更通知 e1 by u]: 远端勘误\n远端Markdown兜底正文。\n'
            }

        def local_read(vid: str, src: str, start: int | None, end: int | None, page: int | None, mode: str) -> dict[str, Any]:
            if mode == "outline":
                secs = [{"title": f"节 {i}", "line": i} for i in range(80)]
                txt = "\n".join(f"S{i} " + ("x" * 60) for i in range(80))
                return {"sections": secs, "text": txt}
            big_lines = "\n".join(f"第{i}行 " + ("a" * 100) for i in range(1, 50))
            return {"source": src, "start": start or 1, "end": 49, "text": big_lines}

        def remote_read(vid: str, src: str, start: int | None, end: int | None, page: int | None, mode: str, omit_q: bool, _tok: CancelToken) -> dict[str, Any]:
            return {"source": src, "start": 1, "end": 15, "text": "远端扩展阅读全文内容"}

        executor = AgentToolExecutor(
            pool=pool,
            vault_meta={
                "local_a": {"id": "local_a", "name": "本地库", "kind": "local", "sensitive": False},
                "rem_ok": {"id": "rem_ok", "name": "远端库", "kind": "remote", "sensitive": False},
                "rem_fail": {"id": "rem_fail", "name": "故障远端", "kind": "remote", "sensitive": False},
            },
            force_omit_query=True,
            local_context_fn=local_ctx,
            remote_context_fn=remote_ctx,
            local_read_fn=local_read,
            remote_read_fn=remote_read,
            local_errata_fn=lambda vid, src: [{"id": "loc-e", "author": "wxk", "text": "本地勘误提示"}],
        )
        tok = CancelToken()

        # 1. Whitelist & unauthorized vault
        r_bad = executor.execute("wiki_remember", {"vault": "local_a", "text": "x"}, tok)
        self.assertIn("not allowed", r_bad["tool_text"])
        r_unauth = executor.execute("kb_context", {"vault": "secret_unauth", "question": "q"}, tok)
        self.assertIn("not authorized", r_unauth["tool_text"])
        self.assertEqual(called, [])

        # 2. Virtual memory path rejected
        r_mem = executor.execute("kb_read", {"vault": "local_a", "source": "补充/mem-1.md"}, tok)
        self.assertIn("工作记忆条目", r_mem["tool_text"])

        # 3. Outline does NOT add citations & caps sections/chars
        r_out = executor.execute("kb_read", {"vault": "local_a", "source": "doc.md", "mode": "outline"}, tok)
        self.assertEqual(r_out["citations"], [])
        self.assertLessEqual(r_out["hits_count"], KB_READ_OUTLINE_MAX_SECTIONS)
        self.assertLessEqual(len(r_out["tool_text"]), KB_READ_OUTLINE_MAX_CHARS + 120)
        self.assertEqual(len(pool.snapshot()[0]), 0)

        # 4. Lines hard truncation + local errata injection
        r_lines = executor.execute("kb_read", {"vault": "local_a", "source": "doc.md", "start": 1, "end": 50, "mode": "lines"}, tok)
        self.assertIn("已按", r_lines["tool_text"])
        self.assertIn("本地勘误提示", r_lines["tool_text"])
        body_part = r_lines["tool_text"].split("\n", 1)[1].split("\n> 📌")[0]
        self.assertLessEqual(len(body_part), KB_READ_LINES_MAX_CHARS)

        # 5. Remote markdown fallback + remote errata carry-over on kb_read
        r_rem_ctx = executor.execute("kb_context", {"vault": "rem_ok", "question": "测试"}, tok)
        self.assertEqual(r_rem_ctx["hits_count"], 1)
        self.assertIn("远端Markdown兜底正文", r_rem_ctx["tool_text"])
        self.assertIn("remote_ctx:rem_ok:True", called)

        r_rem_read = executor.execute("kb_read", {"vault": "rem_ok", "source": "remote/a.md", "start": 1, "end": 15}, tok)
        self.assertIn("Merged citation", r_rem_read["tool_text"])
        self.assertIn("远端勘误", r_rem_read["tool_text"])

        # 6. Fallback retrieve isolates single-vault error
        fb = executor.fallback_retrieve_all("兜底问题", tok)
        self.assertTrue(fb["handled_by_pool"])
        self.assertEqual(len(fb["errors"]), 1)
        self.assertEqual(fb["errors"][0]["vault"], "rem_fail")
        self.assertGreaterEqual(len(fb["citations"]), 2)

    def test_telemetry_and_write_audit_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "telemetry.sqlite"
            audit_path = tmp / "audit.jsonl"
            with TelemetryStore(db_path=db_path, async_writer=False, enabled=True) as store:
                # Direct TelemetryStore omit_query=True wipes missing_concepts & hit_sources too
                store.record(
                    {
                        "vault_id": "v1",
                        "tool": "wiki_context",
                        "query": "SECRET_QUERY",
                        "omit_query": True,
                        "focus_terms": ["SECRET_TERM"],
                        "expanded_terms": ["SECRET_EXP"],
                        "missing_concepts": ["SECRET_MISSING"],
                        "hit_sources": ["secret/path/contract.md"],
                        "wiki_count": 1,
                        "primary_count": 2,
                    }
                )
                store.record(
                    {
                        "vault_id": "v2",
                        "tool": "wiki_context",
                        "query": "NORMAL_QUERY",
                        "omit_query": False,
                        "focus_terms": ["NORM_TERM"],
                        "missing_concepts": ["NORM_MISS"],
                        "hit_sources": ["public/doc.md"],
                        "primary_count": 1,
                    }
                )

                with contextlib.closing(sqlite3.connect(db_path)) as con:
                    rows = con.execute(
                        "SELECT vault_id, query_redacted, missing_concepts_json, hit_sources_json, focus_terms_json, primary_count FROM mcp_invocations ORDER BY id"
                    ).fetchall()

                self.assertEqual(rows[0][0], "v1")
                self.assertEqual(rows[0][1], "")
                self.assertEqual(json.loads(rows[0][2]), [])
                self.assertEqual(json.loads(rows[0][3]), [])
                self.assertEqual(json.loads(rows[0][4]), [])
                self.assertEqual(rows[0][5], 2)

                self.assertEqual(rows[1][0], "v2")
                self.assertEqual(rows[1][1], "NORMAL_QUERY")
                self.assertEqual(json.loads(rows[1][2]), ["NORM_MISS"])
                self.assertEqual(json.loads(rows[1][3]), ["public/doc.md"])

                # KBService._record_telemetry + _write_audit respect sensitive & omit_query
                svc = KBService.__new__(KBService)
                svc.cfg = SimpleNamespace(name="gw_vault", sensitive=False)
                svc.telemetry = store
                svc.telemetry_vault_id = "gw_vault"
                svc.telemetry_mode = "http"
                svc.client_name = "cli"
                svc._audit_log = str(audit_path)
                svc._audit_lock = threading.Lock()

                p = Principal(uid="alice")
                args_omit = {"question": "SENSITIVE_Q", "focus_terms": ["SENSITIVE_FT"], "omit_query": True}
                out_sample = {"primary_hits": [{"source": "secret/file.md"}], "missing_concepts": ["SENSITIVE_MC"]}
                svc._write_audit("alice", "wiki_context", args_omit, out_sample, 12.0)
                svc._record_telemetry(principal=p, tool="wiki_context", args=args_omit, out=out_sample, elapsed_ms=12.0, is_err=False, is_remote=True)

                # Also check cfg.sensitive=True even without args["omit_query"]
                svc.cfg = SimpleNamespace(name="sens_vault", sensitive=True)
                args_plain = {"question": "LOCAL_SENS_Q"}
                svc._write_audit("alice", "wiki_context", args_plain, out_sample, 8.0)

                audit_lines = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(len(audit_lines), 2)
                for rec in audit_lines:
                    self.assertEqual(rec["query"], "")
                    self.assertEqual(rec["missing_concepts"], [])

    def test_end_to_end_agent_answer_with_executor(self) -> None:
        llm = _MiniLLMServer()
        try:
            def llm_handler(idx: int, _body: dict[str, Any]) -> list[dict[str, Any]]:
                if idx == 0:
                    return [
                        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "kb_context", "arguments": '{"vault":"v1","question":"导高"}'}}]}, "finish_reason": "tool_calls"}]}
                    ]
                if idx == 1:
                    return [
                        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "c2", "type": "function", "function": {"name": "kb_read", "arguments": '{"vault":"v1","source":"spec.md","mode":"outline"}'}}]}, "finish_reason": "tool_calls"}]}
                    ]
                if idx == 2:
                    return [
                        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "c3", "type": "function", "function": {"name": "kb_read", "arguments": '{"vault":"v1","source":"spec.md","start":1,"end":30,"mode":"lines"}'}}]}, "finish_reason": "tool_calls"}]}
                    ]
                return [
                    {"choices": [{"index": 0, "delta": {"content": "根据规范，导高为 5300-6330mm [1]。"}, "finish_reason": "stop"}]}
                ]

            llm.handler_fn = llm_handler
            pool = EvidencePool()
            executor = AgentToolExecutor(
                pool=pool,
                vault_meta={"v1": {"id": "v1", "name": "轨交库", "kind": "local", "sensitive": False}},
                local_context_fn=lambda v, q, ft, mt: {
                    "primary_hits": [{"source": "spec.md", "heading": "导高", "line_start": 10, "line_end": 15, "content": "WINDOW_5300"}]
                },
                local_read_fn=lambda v, s, st, en, pg, m: (
                    {"sections": [{"title": "第1章", "line": 1}], "text": "1. 第1章 (L1)"}
                    if m == "outline"
                    else {"source": s, "start": st, "end": en, "text": "\n".join(f"第{i}行 导高标准值为 5300-6330mm。" for i in range(1, 21))}
                ),
            )
            events = list(
                agent_answer(
                    question="导高标准是多少？",
                    vault_catalog=[{"id": "v1", "name": "轨交库", "docs": 10}],
                    execute_tool=executor.execute,
                    fallback_retrieve_all=executor.fallback_retrieve_all,
                    get_evidence_snapshot=pool.snapshot,
                    llm_runtime={
                        "protocol": "openai",
                        "base_url": llm.base_url,
                        "model": "test",
                        "api_key": "k",
                    },
                    tool_support_cache=ToolSupportCache(),
                )
            )
            cits, _ = pool.snapshot()
            self.assertEqual(len(cits), 1)
            self.assertEqual(cits[0]["line_start"], 1)
            self.assertEqual(cits[0]["line_end"], 20)
            self.assertIn("5300-6330mm [1]", "".join(p for e, p in events if e == "delta"))
        finally:
            llm.close()

    def test_evidence_pool_orders_wiki_and_primary_by_score_when_scored(self) -> None:
        # 1. Primary score > wiki score -> primary gets [1]
        pool1 = EvidencePool()
        pool1.add_context_result(
            "v1",
            "个人库",
            {
                "wiki_hits": [{"source": "知识库/救援函.md", "heading": "概述", "line_start": 1, "line_end": 5, "score": 7.74, "content": "WIKI"}],
                "primary_hits": [
                    {"source": "史料/个人账号.md", "heading": "账号", "line_start": 10, "line_end": 20, "score": 22.65, "content": "PRIMARY_HIGH"},
                    {"source": "史料/保单.pdf", "heading": "第1页", "line_start": 5, "line_end": 8, "score": 8.52, "content": "PRIMARY_MED"},
                ],
            },
        )
        cits1, _ = pool1.snapshot()
        self.assertEqual([c["source"] for c in cits1], ["史料/个人账号.md", "史料/保单.pdf", "知识库/救援函.md"])
        self.assertEqual([c["n"] for c in cits1], [1, 2, 3])

        # 2. Wiki score > primary score -> wiki gets [1]
        pool2 = EvidencePool()
        pool2.add_context_result(
            "v2",
            "公司库",
            {
                "wiki_hits": [{"source": "知识库/OKR.md", "heading": "概览", "line_start": 1, "line_end": 10, "score": 69.0, "content": "WIKI_HIGH"}],
                "primary_hits": [{"source": "史料/方案.md", "heading": "背景", "line_start": 1, "line_end": 5, "score": 21.7, "content": "PRIMARY_LOW"}],
            },
        )
        cits2, _ = pool2.snapshot()
        self.assertEqual([c["source"] for c in cits2], ["知识库/OKR.md", "史料/方案.md"])
        self.assertEqual([c["n"] for c in cits2], [1, 2])

        # 3. Missing score on any item preserves legacy wiki -> primary order
        pool3 = EvidencePool()
        pool3.add_context_result(
            "v3",
            "兜底库",
            {
                "wiki_hits": [{"source": "知识库/w.md", "heading": "W", "line_start": 1, "line_end": 2, "content": "W"}],
                "primary_hits": [{"source": "史料/p.md", "heading": "P", "line_start": 1, "line_end": 2, "content": "P"}],
            },
        )
        cits3, _ = pool3.snapshot()
        self.assertEqual([c["source"] for c in cits3], ["知识库/w.md", "史料/p.md"])

    def test_kb_search_local_remote_404_fallback_and_two_phase_parallel_order(self) -> None:
        import time
        import urllib.error
        from concurrent.futures import ThreadPoolExecutor

        pool = EvidencePool()

        def local_search(vid: str, q: str, k: int, kind: str | None = None) -> dict[str, Any]:
            if q == "slow":
                time.sleep(0.08)
            return {
                "hits": [
                    {
                        "source": f"{q}.md",
                        "heading": "H1",
                        "line_start": 1,
                        "line_end": 12,
                        "score": 15.0,
                        "snippet": f"命中内容 {q}",
                    }
                ],
                "wiki_hits": [],
            }

        def remote_search(vid: str, q: str, k: int, kind: str | None, omit_q: bool, _tok: CancelToken) -> dict[str, Any]:
            if vid == "rem_legacy":
                raise urllib.error.HTTPError("http://legacy/v1/search", 404, "Not Found", {}, None)
            return {
                "hits": [
                    {"source": "rem_doc.md", "heading": "R1", "line_start": 5, "line_end": 10, "snippet": "远端搜索片段"}
                ],
                "wiki_hits": [],
            }

        executor = AgentToolExecutor(
            pool=pool,
            vault_meta={
                "v_loc": {"id": "v_loc", "name": "本地库", "kind": "local", "sensitive": False},
                "rem_ok": {"id": "rem_ok", "name": "新版远端", "kind": "remote", "sensitive": False},
                "rem_legacy": {"id": "rem_legacy", "name": "旧版远端", "kind": "remote", "sensitive": False},
            },
            local_search_fn=local_search,
            remote_search_fn=remote_search,
            local_errata_fn=lambda vid, src: [{"id": "e1", "text": f"勘误:{src}"}],
        )
        tok = CancelToken()

        # 1. Parallel prepare_call (idx 0 slower than idx 1), then deterministic commit_call in original index order
        calls = [
            ("kb_search", {"vault": "v_loc", "query": "slow", "k": 5}),
            ("kb_search", {"vault": "rem_ok", "query": "fast", "k": 5}),
        ]
        with ThreadPoolExecutor(max_workers=2) as tp:
            futs = [tp.submit(executor.prepare_call, name, args, tok) for name, args in calls]
            prepared = [f.result() for f in futs]

        res0 = executor.commit_call(prepared[0])
        res1 = executor.commit_call(prepared[1])
        self.assertEqual(res0["citations"][0]["n"], 1)
        self.assertEqual(res0["citations"][0]["source"], "slow.md")
        self.assertIn("勘误:slow.md", res0["tool_text"])
        self.assertEqual(res1["citations"][0]["n"], 2)
        self.assertEqual(res1["citations"][0]["source"], "rem_doc.md")

        # 2. Legacy gateway 404 gracefully suggests kb_context without raising
        res_404 = executor.execute("kb_search", {"vault": "rem_legacy", "query": "test"}, tok)
        self.assertIn("kb_context", res_404["tool_text"])
        self.assertEqual(res_404["hits_count"], 0)

    def test_markdown_fallback_strict_other_matches_and_read_candidates_none_safe(self) -> None:
        md = """## 二、 一手史料原文证据
### [S1] 史料/长文.md | 核心章节 | L1-L20 (本节 L1-L150) | 继续深读: wiki_read(source="史料/长文.md", start=21, end=80)
> 📄 文档头信息 (摘自本文 L1-L5，可据以比对来源/日期；数值与条款以正文为准): v2.0
> 📍 本文其他命中位置: L85-L92 (阈值); L125-L132 (参数, 复核)
首段正文。

### [S2] 史料/手册.pdf | Page 2 | Read more: wiki_read(source="史料/手册.pdf", page_num=1)
第2页正文。
"""
        parsed = parse_context_markdown_fallback(md)
        s1, s2 = parsed["primary_hits"]
        self.assertIsNone(s1["score"])
        self.assertTrue(s1["windowed"])
        self.assertEqual(s1["read_more"], {"source": "史料/长文.md", "start": 21, "end": 80})
        # Strictly extracted from > 📍, NOT > 📄 L1-L5
        self.assertEqual(
            s1["other_matches"],
            [{"start": 85, "end": 92}, {"start": 125, "end": 132}],
        )
        self.assertTrue(s2["windowed"])
        self.assertEqual(s2["page_num"], 1)
        self.assertEqual(s2["read_more"], {"source": "史料/手册.pdf", "page_num": 1})
        self.assertEqual(s2["other_matches"], [])

        pool = EvidencePool()

        def local_ctx(vid: str, q: str, ft: list[str] | None, max_tok: int) -> dict[str, Any]:
            return {
                "primary_hits": [
                    {
                        "source": "补充/mem-ignore.md",
                        "line_start": 1,
                        "line_end": 5,
                        "windowed": True,
                        "score": 99.0,
                        "read_more": {"source": "补充/mem-ignore.md", "start": 6, "end": 20},
                        "content": "记忆",
                    },
                    {
                        "source": "doc_none.md",
                        "line_start": 1,
                        "line_end": 15,
                        "windowed": True,
                        "score": None,
                        "read_more": {"source": "doc_none.md", "start": 16, "end": 60},
                        "content": "无分值",
                    },
                    {
                        "source": "doc_scored.md",
                        "line_start": 1,
                        "line_end": 15,
                        "windowed": True,
                        "score": 12.5,
                        "other_matches": [{"start": 110, "end": 120}],
                        "read_more": {"source": "doc_scored.md", "start": 16, "end": 60},
                        "content": "有分值",
                    },
                ]
            }

        executor = AgentToolExecutor(
            pool=pool,
            vault_meta={"v_loc": {"id": "v_loc", "name": "本地库", "kind": "local", "sensitive": False}},
            local_context_fn=local_ctx,
        )
        res = executor.execute("kb_context", {"vault": "v_loc", "question": "测试"}, CancelToken())
        cands = res.get("read_candidates") or []
        self.assertFalse(any(c["source"].startswith("补充/") for c in cands))
        self.assertEqual(cands[0]["source"], "doc_scored.md")
        self.assertEqual(cands[0]["kind"], "other_match")
        self.assertEqual(cands[0]["start"], 110)
        self.assertEqual(cands[-1]["source"], "doc_none.md")
        self.assertIsNone(cands[-1]["score"])


if __name__ == "__main__":
    unittest.main()
