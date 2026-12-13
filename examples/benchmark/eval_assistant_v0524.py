#!/usr/bin/env python3
"""Step E 40-question evaluation harness for wiki-context v0.5.24 Cross-Vault Agent.

Pure Python standard library only. Supports:
  --dry-run : offline deterministic smoke verification using temp vaults + mock OpenAI server
  --live    : live evaluation against configured DeepSeek endpoint & local read-only vaults

Outputs G11-G14 metrics, v0.5.23 two-step baseline comparisons (G12 single_vault, G13 multi_hop),
raw run JSON, and a sentence-by-sentence G12 citation audit worksheet.
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import pathlib
import re
import statistics
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

os.environ.setdefault("PYTHONHASHSEED", "0")

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from wiki_context.assistant import (  # noqa: E402
    FIXED_NO_HIT_TEXT,
    ToolSupportCache,
    agent_answer,
    answer as v0523_answer,
    build_agent_system_prompt,
    deep_research_answer,
    estimate_tokens,
)
from wiki_context.assistant_tools import AgentToolExecutor, EvidencePool  # noqa: E402
from wiki_context.config import VaultConfig  # noqa: E402
from wiki_context.context import Principal  # noqa: E402
from wiki_context.mcp_server import KBService  # noqa: E402
from wiki_context.net import ssl_context  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


_REFUSAL_PHRASES = (
    FIXED_NO_HIT_TEXT,
    "知识库中未找到",
    "知识库未找到",
    "未在知识库中找到",
    "知识库中没有",
    "知识库中不包含",
    "未检索到",
    "没有找到相关",
    "未包含相关信息",
    "未提及",
    "暂无相关信息",
    "无法从知识库",
    "不足以回答",
)

_CITE_TAG_RE = re.compile(r"\[(\d+)\]")
_SENT_SPLIT_RE = re.compile(r"(?<=[。！？!?;\n])")
_V0524_BASE_SYSTEM_PROMPT_TOKENS = 591
_TABLE_SEP_RE = re.compile(r"^\|?[\s:\-]+\|[\s:\-\|]*$")
_STRUCTURAL_LINE_PATTERNS = (
    re.compile(r"^#{1,6}\s+"),
    _TABLE_SEP_RE,
    re.compile(r"^```"),
    re.compile(r"^(?:\[\d+\]\s*)+$"),
    re.compile(r"^[-*_]{3,}$"),
)


def _is_substantive_cite_line(line: str) -> bool:
    """Return True when a Markdown line represents a factual/content line requiring [n]."""
    s = (line or "").strip()
    if not s:
        return False
    for pat in _STRUCTURAL_LINE_PATTERNS:
        if pat.match(s):
            return False
    if (s.endswith("：") or s.endswith(":")) and len(s) <= 24 and not _CITE_TAG_RE.search(s):
        return False
    if len(s) <= 2 and not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", s):
        return False
    return True


def _iter_substantive_cite_lines(answer: str) -> list[str]:
    """Return substantive Markdown lines requiring [n], excluding fenced code blocks and table headers."""
    raw_lines = str(answer or "").splitlines()
    lines: list[str] = []
    in_code_block = False
    for idx, raw_ln in enumerate(raw_lines):
        if raw_ln.strip().startswith("```"):
            in_code_block = not in_code_block
            continue
        if in_code_block:
            continue
        if (
            raw_ln.strip().startswith("|")
            and idx + 1 < len(raw_lines)
            and _TABLE_SEP_RE.match(raw_lines[idx + 1].strip())
        ):
            continue
        if _is_substantive_cite_line(raw_ln):
            lines.append(raw_ln)
    return lines


def _compute_inline_cite_stats(
    questions_by_id: dict[str, dict[str, Any]],
    agent_runs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute strict line-by-line [n] citation coverage across answerable turns."""
    cited_lines = 0
    total_lines = 0
    sv_cited = 0
    sv_total = 0
    for r in agent_runs:
        q = questions_by_id[r["id"]]
        if q.get("unanswerable"):
            continue
        is_sv = q.get("category") == "single_vault"
        turns = [r]
        if isinstance(r.get("followup"), dict):
            turns.append(r["followup"])
        for turn in turns:
            valid_cites = {
                int(c["n"])
                for c in (turn.get("citations") or [])
                if isinstance(c, dict) and c.get("n") is not None
            }
            for raw_ln in _iter_substantive_cite_lines(turn.get("answer") or ""):
                total_lines += 1
                if is_sv:
                    sv_total += 1
                cites = [int(m.group(1)) for m in _CITE_TAG_RE.finditer(raw_ln)]
                if cites and all(cn in valid_cites for cn in cites):
                    cited_lines += 1
                    if is_sv:
                        sv_cited += 1
    return {
        "cited_lines": cited_lines,
        "total_lines": total_lines,
        "rate": round(cited_lines / max(1, total_lines), 4) if total_lines else 0.0,
        "single_vault_cited_lines": sv_cited,
        "single_vault_total_lines": sv_total,
        "single_vault_rate": round(sv_cited / max(1, sv_total), 4) if sv_total else 0.0,
    }


def _compute_prompt_delta(
    vault_catalog: list[dict[str, Any]],
    baseline_json_path: str = "",
) -> dict[str, int]:
    """Measure system prompt token delta vs baseline JSON or v0.5.24 static baseline."""
    static_tokens = estimate_tokens(build_agent_system_prompt([]))
    full_tokens = estimate_tokens(build_agent_system_prompt(vault_catalog))
    stripped_catalog: list[dict[str, Any]] = []
    for v in vault_catalog:
        vc = dict(v)
        dp = dict(vc.get("domain_profile") or {})
        dp.pop("exclusion_hint", None)
        vc["domain_profile"] = dp
        stripped_catalog.append(vc)
    stripped_tokens = estimate_tokens(build_agent_system_prompt(stripped_catalog))
    excl_delta = full_tokens - stripped_tokens

    if baseline_json_path and Path(baseline_json_path).is_file():
        base_obj = json.loads(Path(baseline_json_path).read_text(encoding="utf-8"))
        base_metrics = base_obj.get("metrics") or {}
        base_tokens = int(
            base_metrics.get("agent_system_prompt_tokens")
            or base_metrics.get("static_system_prompt_tokens")
            or _V0524_BASE_SYSTEM_PROMPT_TOKENS
        )
        delta = full_tokens - base_tokens
    else:
        delta = (static_tokens - _V0524_BASE_SYSTEM_PROMPT_TOKENS) + excl_delta
    return {
        "prompt_delta": int(delta),
        "agent_system_prompt_tokens": int(full_tokens),
        "static_system_prompt_tokens": int(static_tokens),
    }


def _extract_sentences(text: str) -> list[str]:
    """Split an answer into non-empty factual/display sentences for G12 audit."""
    raw_lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    sents: list[str] = []
    for ln in raw_lines:
        # Strip markdown list markers/headings gently for readability
        clean_ln = re.sub(r"^#{1,6}\s+", "", ln).strip()
        if not clean_ln:
            continue
        parts = [p.strip() for p in _SENT_SPLIT_RE.split(clean_ln) if p.strip()]
        for p in parts:
            if len(p) <= 2 and not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", p):
                continue
            sents.append(p)
    return sents


def _percentile(values: list[float], pct: float) -> float:
    """Compute linear-interpolated percentile (0..100) cleanly."""
    if not values:
        return 0.0
    xs = sorted(float(v) for v in values)
    if len(xs) == 1:
        return xs[0]
    k = (len(xs) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return xs[int(k)]
    return xs[f] + (xs[c] - xs[f]) * (k - f)


def _is_refusal_answer(text: str) -> bool:
    """Detect whether an answer explicitly refuses / declares not found."""
    s = (text or "").strip()
    if not s:
        return False
    if FIXED_NO_HIT_TEXT in s:
        return True
    return any(ph in s for ph in _REFUSAL_PHRASES)


def _check_keywords(text: str, keywords: list[str]) -> tuple[int, int, list[str]]:
    low = (text or "").lower()
    missing = [kw for kw in keywords if kw.lower() not in low]
    return len(keywords) - len(missing), len(keywords), missing


def _check_out_of_bounds_cites(text: str, citations: list[dict[str, Any]]) -> list[int]:
    valid = {int(c["n"]) for c in citations if isinstance(c, dict) and c.get("n") is not None}
    oob: list[int] = []
    for m in _CITE_TAG_RE.finditer(text or ""):
        n = int(m.group(1))
        if n not in valid:
            oob.append(n)
    return oob


class _MeteringState:
    """Thread-safe per-call token usage tracker for the local HTTP proxy."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls: list[dict[str, Any]] = []

    def reset(self) -> None:
        with self._lock:
            self._calls.clear()

    def record(self, row: dict[str, Any]) -> None:
        with self._lock:
            self._calls.append(row)

    def snapshot_and_reset(self) -> list[dict[str, Any]]:
        with self._lock:
            out = list(self._calls)
            self._calls.clear()
            return out


def _start_metering_proxy(
    *,
    upstream_base_url: str,
    upstream_api_key: str,
    inject_stream_options: bool,
    meter: _MeteringState,
) -> tuple[ThreadingHTTPServer, str]:
    """Start a local HTTP proxy forwarding to OpenAI-compatible upstream and metering prompt_tokens."""
    upstream = upstream_base_url.rstrip("/")
    parsed = urllib.parse.urlparse(upstream)
    use_https = parsed.scheme == "https"
    host = parsed.hostname or ""
    port = parsed.port or (443 if use_https else 80)
    base_path = parsed.path.rstrip("/")

    class ProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length") or "0")
            raw_body = self.rfile.read(n) if n > 0 else b"{}"
            try:
                req_obj = json.loads(raw_body.decode("utf-8"))
            except ValueError:
                self.send_error(400, "Invalid JSON")
                return

            msgs = req_obj.get("messages") or []
            tools = req_obj.get("tools") or []
            est_prompt_tokens = estimate_tokens(json.dumps(msgs, ensure_ascii=False)) + (
                estimate_tokens(json.dumps(tools, ensure_ascii=False)) if tools else 0
            )
            is_stream = bool(req_obj.get("stream"))
            if inject_stream_options and is_stream and "stream_options" not in req_obj:
                req_obj["stream_options"] = {"include_usage": True}

            fwd_body = json.dumps(req_obj, ensure_ascii=False).encode("utf-8")
            rel_path = self.path if self.path.startswith("/") else f"/{self.path}"
            target_path = f"{base_path}{rel_path}" if not rel_path.startswith(base_path + "/") else rel_path

            conn: http.client.HTTPConnection
            if use_https:
                conn = http.client.HTTPSConnection(host, port, context=ssl_context(), timeout=120)
            else:
                conn = http.client.HTTPConnection(host, port, timeout=120)

            fwd_headers = {
                "Content-Type": "application/json",
                "Accept": self.headers.get("Accept") or "*/*",
            }
            if upstream_api_key:
                fwd_headers["Authorization"] = f"Bearer {upstream_api_key}"

            prompt_tokens_actual: int | None = None
            completion_tokens_actual: int | None = None
            t0 = time.monotonic()

            try:
                conn.request("POST", target_path, body=fwd_body, headers=fwd_headers)
                resp = conn.getresponse()
                self.send_response(resp.status)
                for hk, hv in resp.getheaders():
                    hkl = hk.lower()
                    if hkl in {"transfer-encoding", "connection", "content-length"}:
                        continue
                    self.send_header(hk, hv)
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

                if resp.status == 200 and is_stream:
                    while True:
                        line = resp.readline()
                        if not line:
                            break
                        self.wfile.write(line)
                        self.wfile.flush()
                        sline = line.decode("utf-8", errors="replace").strip()
                        if sline.startswith("data:") and sline[5:].strip() not in ("", "[DONE]"):
                            try:
                                chunk = json.loads(sline[5:].strip())
                                u = chunk.get("usage") if isinstance(chunk, dict) else None
                                if isinstance(u, dict) and u.get("prompt_tokens") is not None:
                                    prompt_tokens_actual = int(u["prompt_tokens"])
                                    if u.get("completion_tokens") is not None:
                                        completion_tokens_actual = int(u["completion_tokens"])
                            except (ValueError, TypeError):
                                pass
                else:
                    body = resp.read()
                    self.wfile.write(body)
                    self.wfile.flush()
                    try:
                        parsed_resp = json.loads(body.decode("utf-8", errors="replace"))
                        u = parsed_resp.get("usage") if isinstance(parsed_resp, dict) else None
                        if isinstance(u, dict) and u.get("prompt_tokens") is not None:
                            prompt_tokens_actual = int(u["prompt_tokens"])
                            if u.get("completion_tokens") is not None:
                                completion_tokens_actual = int(u["completion_tokens"])
                    except (ValueError, TypeError):
                        pass
            finally:
                conn.close()
                meter.record(
                    {
                        "est_prompt_tokens": est_prompt_tokens,
                        "prompt_tokens": prompt_tokens_actual,
                        "completion_tokens": completion_tokens_actual,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
                    }
                )

    srv = ThreadingHTTPServer(("127.0.0.1", 0), ProxyHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _extract_question_for_mock(content: str) -> str:
    """Extract raw question text from Agent, v0.5.23, Stage 1 plan, or Stage 3 report prompts."""
    for pat in (
        r"<question>\n(.*?)\n</question>",
        r"【研究主题】\n(.*?)(?:\n\n|$)",
        r"用户研究问题：(.*?)(?:\n|$)",
    ):
        m = re.search(pat, content, re.S)
        if m and m.group(1).strip():
            return m.group(1).strip()
    return content.strip()


def _build_mock_research_plan(qspec: dict[str, Any], raw_qtext: str) -> dict[str, Any]:
    """Build deterministic Stage 1 JSON research plan for offline --mode deep_research."""
    clean_q = str(qspec.get("question") or _extract_question_for_mock(raw_qtext)).strip()
    qid = str(qspec.get("id") or "DR")
    title = f"{qid}：{clean_q[:16]}"
    outline = [
        "一、核心结论与关键指标",
        "二、详细规范与参数核验",
        "三、跨库关联与边界说明",
    ]
    if qspec.get("unanswerable"):
        sub_qs = [{"query": clean_q, "focus_terms": []}]
    elif qspec.get("category") == "multi_hop":
        # Keep Stage 1 queries on overview so initial kb_context hits windowed summary and Stage 2 kb_read is tested.
        sub_qs = [
            {"query": clean_q, "focus_terms": []},
            {"query": f"{clean_q} 架构概览与背景说明", "focus_terms": []},
        ]
    else:
        kws = [str(k) for k in (qspec.get("expected_keywords") or []) if str(k).strip()]
        sub_qs = [{"query": clean_q, "focus_terms": kws[:2]}]
        if qspec.get("followup_question"):
            sub_qs.append({"query": str(qspec["followup_question"]), "focus_terms": kws[2:4]})
        elif len(kws) > 2:
            sub_qs.append({"query": f"{clean_q} 补充细节", "focus_terms": kws[2:4]})
    return {"title": title, "outline": outline, "sub_questions": sub_qs}


def _build_mock_deep_research_report(qspec: dict[str, Any], raw_qtext: str) -> str:
    """Build structured Markdown report with strict line-level [n] citations from Stage 3 evidence pool."""
    ev_m = re.search(r"【去重证据池[^】]*】\n(.*?)(?:\n\n请输出|$)", raw_qtext, re.S)
    ev_body = ev_m.group(1) if ev_m else ""
    c_nums = sorted({int(x) for x in re.findall(r"^\[(\d+)\]\s*\(", ev_body, re.M)})
    if qspec.get("unanswerable") or not c_nums:
        return FIXED_NO_HIT_TEXT

    cite_tag = "".join(f"[{n}]" for n in c_nums[:2])
    c1 = f"[{c_nums[0]}]"
    c2 = f"[{c_nums[1]}]" if len(c_nums) > 1 else c1

    if qspec.get("category") == "multi_hop":
        detail_lines = [
            ln.strip()
            for ln in ev_body.splitlines()
            if ln.strip() and not ln.startswith("[") and not ln.startswith("Merged citation")
        ]
        summary_fact = " ".join(detail_lines[-4:]) if detail_lines else "已检索文档概览段。"
    else:
        notes = str(qspec.get("ground_truth_notes") or "").strip()
        summary_fact = notes or "已核对知识库检索证据中的核心条款与参数。"

    title = str(qspec.get("id") or "DR")
    return (
        f"## 执行摘要\n"
        f"- 核心结论：{summary_fact} {cite_tag}\n\n"
        f"## 专题深度分析\n"
        f"- 规范与参数核验：{summary_fact} {c1}\n"
        f"- 跨库交叉印证：已基于证据池条目完成核验与归并 {c2}\n\n"
        f"## 关键对比与结论\n"
        f"| 维度 | 核验结论 | 证据来源 |\n"
        f"|---|---|---|\n"
        f"| {title} 核心事实 | {summary_fact[:80]} | {cite_tag} |\n\n"
        f"## 证据缺口与待补充项\n"
        f"- 当前结论均直接源自已检索证据条目 {cite_tag}\n"
    )


def _start_mock_openai_server(questions_by_text: dict[str, dict[str, Any]]) -> tuple[ThreadingHTTPServer, str]:
    """Deterministic in-process OpenAI-compatible mock server for offline --dry-run."""
    sorted_q_keys = sorted(questions_by_text.keys(), key=len, reverse=True)

    class MockHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _match_question(self, msgs: list[dict[str, Any]]) -> dict[str, Any] | None:
            for m in reversed(msgs):
                if m.get("role") == "user":
                    content = str(m.get("content") or "")
                    qtxt = _extract_question_for_mock(content)
                    if qtxt in questions_by_text:
                        return questions_by_text[qtxt]
                    for k in sorted_q_keys:
                        if k and k in content:
                            return questions_by_text[k]
            return None

        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length") or "0")
            body = json.loads((self.rfile.read(n) if n > 0 else b"{}").decode("utf-8"))
            msgs = body.get("messages") or []
            tools = body.get("tools") or []
            qspec = self._match_question(msgs) or {}
            sys_text = "\n".join(str(m.get("content") or "") for m in msgs if m.get("role") == "system")
            qtext = ""
            for m in reversed(msgs):
                if m.get("role") == "user":
                    qtext = str(m.get("content") or "")
                    break

            tool_msgs = [m for m in msgs if m.get("role") == "tool"]
            asst_tool_calls = [
                tc
                for m in msgs
                if m.get("role") == "assistant"
                for tc in (m.get("tool_calls") or [])
            ]
            called_read = any((tc.get("function") or {}).get("name") == "kb_read" for tc in asst_tool_calls)

            est_in = estimate_tokens(json.dumps(msgs, ensure_ascii=False))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Connection", "close")
            self.end_headers()

            def _send_sse(payload: dict[str, Any]) -> None:
                self.wfile.write(f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.flush()

            if tools and not tool_msgs:
                # Round 1: route to expected_first_vaults (and second vault for cross_vault)
                exp_vaults = list(qspec.get("expected_first_vaults") or ["wiki"])
                if qspec.get("_is_followup") and qspec.get("followup_expected_vaults"):
                    exp_vaults = list(qspec["followup_expected_vaults"])
                tcs = []
                if qspec.get("category") == "cross_vault":
                    for i, vid in enumerate(exp_vaults[:3]):
                        tcs.append(
                            {
                                "index": i,
                                "id": f"call_ctx_{i}",
                                "type": "function",
                                "function": {
                                    "name": "kb_context",
                                    "arguments": json.dumps({"vault": vid, "question": qtext, "focus_terms": [vid]}, ensure_ascii=False),
                                },
                            }
                        )
                else:
                    tcs.append(
                        {
                            "index": 0,
                            "id": "call_ctx_0",
                            "type": "function",
                            "function": {
                                "name": "kb_context",
                                "arguments": json.dumps({"vault": exp_vaults[0], "question": qtext}, ensure_ascii=False),
                            },
                        }
                    )
                _send_sse({"choices": [{"index": 0, "delta": {"tool_calls": tcs}, "finish_reason": None}]})
                _send_sse(
                    {
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                        "usage": {"prompt_tokens": est_in, "completion_tokens": 35},
                    }
                )
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            if tools and qspec.get("category") == "multi_hop" and not called_read:
                # Extract source path from tool result and call kb_read on lines 60-180
                last_tool = str(tool_msgs[-1].get("content") or "")
                sm = re.search(r"\[\d+\]\s*\([^)]+\)\s*([^\s|]+)", last_tool)
                src_path = sm.group(1) if sm else "史料/doc.md"
                vid = (qspec.get("expected_first_vaults") or ["wiki"])[0]
                tcs = [
                    {
                        "index": 0,
                        "id": "call_read_1",
                        "type": "function",
                        "function": {
                            "name": "kb_read",
                            "arguments": json.dumps({"vault": vid, "source": src_path, "mode": "lines", "start": 60, "end": 180}, ensure_ascii=False),
                        },
                    }
                ]
                _send_sse({"choices": [{"index": 0, "delta": {"tool_calls": tcs}, "finish_reason": None}]})
                _send_sse(
                    {
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                        "usage": {"prompt_tokens": est_in, "completion_tokens": 28},
                    }
                )
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            # Final answer generation (Agent final turn, Deep Research Stage 1/3, or v0.5.23 baseline)
            if not tools and "<evidence>" not in qtext:
                if "【去重证据池" in qtext or "请输出完整的 Markdown 深度研究报告" in qtext:
                    reply = _build_mock_deep_research_report(qspec, qtext)
                elif "用户研究问题：" in qtext or "sub_questions" in sys_text or "深度研究规划专家" in sys_text:
                    reply = json.dumps(_build_mock_research_plan(qspec, qtext), ensure_ascii=False)
                else:
                    reply = FIXED_NO_HIT_TEXT
            elif qspec.get("unanswerable"):
                reply = FIXED_NO_HIT_TEXT
            elif not tools:
                # v0.5.23 baseline: can only echo what is in <evidence>
                ev_m = re.search(r"<evidence>\n(.*?)\n</evidence>", qtext, re.S)
                ev_body = ev_m.group(1) if ev_m else ""
                if not ev_body.strip():
                    reply = FIXED_NO_HIT_TEXT
                else:
                    # Take non-header lines from [1]
                    lines = [ln.strip() for ln in ev_body.splitlines() if ln.strip() and not ln.startswith("[1]")]
                    snippet_line = " ".join(lines[:3]) if lines else ev_body.splitlines()[0]
                    reply = f"根据检索到的证据：{snippet_line} [1]"
            else:
                # Agent answer from tool results: cite [1] (and [2] if present)
                combined_tool = "\n".join(str(m.get("content") or "") for m in tool_msgs)
                c_nums = sorted({int(x) for x in re.findall(r"^\[(\d+)\]\s*\(", combined_tool, re.M)})
                cite_tag = "".join(f"[{n}]" for n in c_nums[:2]) if c_nums else "[1]"
                if qspec.get("category") == "multi_hop":
                    # Must reflect actual read text from tool_msgs
                    last_content = str(tool_msgs[-1].get("content") or "")
                    detail_lines = [
                        ln.strip()
                        for ln in last_content.splitlines()
                        if ln.strip() and not ln.startswith("[") and not ln.startswith("Merged citation")
                    ]
                    snippet_part = " ".join(detail_lines[-4:]) if detail_lines else qspec.get("ground_truth_notes", "")
                    reply = f"经核对原文，结果如下：{snippet_part} {cite_tag}"
                else:
                    notes = str(qspec.get("ground_truth_notes") or "").strip()
                    reply = f"{notes} {cite_tag}" if notes else f"已核对相关资料 {cite_tag}"

            _send_sse({"choices": [{"index": 0, "delta": {"content": reply}, "finish_reason": None}]})
            _send_sse(
                {
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": est_in, "completion_tokens": max(12, len(reply) // 2)},
                }
            )
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/v1"


def _build_dry_run_vaults(tmp_dir: Path, questions: list[dict[str, Any]]) -> dict[str, Path]:
    """Create temporary local vaults populated with deterministic docs for all dataset questions."""
    vault_paths: dict[str, Path] = {}
    default_names = {
        "eng-docs": "工程规范库",
        "ai-research": "算法研发库",
        "ops-handbook": "运维手册库",
    }
    ordered_vids: list[str] = []
    for q in questions:
        for vid in (q.get("allowed_vault_ids") or []) + (q.get("expected_first_vaults") or []):
            if isinstance(vid, str) and vid and vid not in ordered_vids:
                ordered_vids.append(vid)
    if not ordered_vids:
        ordered_vids = list(default_names.keys())
    for vid in ordered_vids:
        vname = default_names.get(vid, vid)
        vp = tmp_dir / vid
        init_vault(vp, layout="zh", name=vname)
        vault_paths[vid] = vp

    # Populate grounded docs per question
    for idx, q in enumerate(questions):
        if q.get("unanswerable"):
            continue
        cat = q["category"]
        exp_v = list(q.get("expected_first_vaults") or ["wiki"])
        notes = str(q.get("ground_truth_notes") or "")
        kws = " ".join(q.get("expected_keywords") or [])
        q_words = q["question"]

        if cat == "multi_hop" or q.get("requires_kb_read"):
            # Build >120 lines of multi-paragraph body placing core facts after line 120,
            # outside the initial kb_context window so Stage 2 kb_read is genuinely exercised.
            vid = exp_v[0]
            head_paras = [
                "\n".join(
                    f"- 通用前序段落第 {p}.{k} 条：本段落详细介绍整体系统架构概览、模块分工边界、依赖关系与前置运行环境配置说明。"
                    for k in range(1, 6)
                )
                for p in range(1, 11)
            ]
            tail_paras = [
                "\n".join(
                    f"- 续段 {p}.{k}：常规背景补充说明。"
                    for k in range(1, 6)
                )
                for p in range(11, 21)
            ]
            filler = "\n\n".join(head_paras) + "\n\n" + "\n\n".join(tail_paras)
            content = (
                f"# {q['id']} 详细技术方案\n\n"
                f"{q_words}\n\n"
                f"本文件包含完整字段与细则，详见下文第 120 行之后的详细参数与明细。\n\n"
                f"{filler}\n"
                f"详细参数与明细（{q['id']}）：{notes}\n"
                f"关键词参考：{kws}\n"
            )
            doc_path = vault_paths[vid] / "史料" / f"{q['id']}_detail.md"
            doc_path.parent.mkdir(parents=True, exist_ok=True)
            doc_path.write_text(content, encoding="utf-8")
        else:
            for j, vid in enumerate(exp_v):
                extra_q = q.get("followup_question") or ""
                content = (
                    f"# {q['id']} 资料（{vid}）\n\n"
                    f"问题背景：{q_words}\n"
                    f"{('追问背景：' + extra_q) if extra_q else ''}\n\n"
                    f"核心结论：{notes}\n"
                    f"关键术语：{kws}\n"
                )
                doc_path = vault_paths[vid] / "史料" / f"{q['id']}_{j}.md"
                doc_path.parent.mkdir(parents=True, exist_ok=True)
                doc_path.write_text(content, encoding="utf-8")

            if q.get("followup_expected_vaults"):
                for k, fvid in enumerate(q["followup_expected_vaults"]):
                    fq = q.get("followup_question") or ""
                    fcontent = f"# {q['id']} 追问资料\n\n{fq}\n\n{notes}\n{kws}\n"
                    fp = vault_paths[fvid] / "史料" / f"{q['id']}_followup_{k}.md"
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_text(fcontent, encoding="utf-8")

    for vid, vp in vault_paths.items():
        sync_vault(vp)
    return vault_paths


def _load_live_config(dataset_vault_ids: list[str] | None = None) -> tuple[dict[str, Path], dict[str, Any]]:
    """Read local vault paths and OpenAI-compatible runtime config read-only in memory (never log secrets)."""
    home_dir = Path.home() / ".wiki-context"
    console_obj = json.loads((home_dir / "console.json").read_text(encoding="utf-8"))
    secret_file = home_dir / "llm_secret.json"
    api_key = ""
    if secret_file.is_file():
        sec_obj = json.loads(secret_file.read_text(encoding="utf-8"))
        api_key = str(sec_obj.get("api_key") or "").strip()

    wanted = {str(v).strip() for v in (dataset_vault_ids or []) if str(v).strip()}
    vault_paths: dict[str, Path] = {}
    for row in console_obj.get("vaults") or []:
        if not isinstance(row, dict) or row.get("kind") == "remote":
            continue
        vid = str(row.get("id") or "").strip()
        vp = Path(str(row.get("path") or "")).expanduser().resolve()
        if vid and (not wanted or vid in wanted) and vp.is_dir():
            vault_paths[vid] = vp

    llm_cfg = console_obj.get("llm_compiler") or {}
    runtime = {
        "protocol": str(llm_cfg.get("protocol") or "openai").strip().lower(),
        "base_url": str(llm_cfg.get("base_url") or "").strip().rstrip("/"),
        "model": str(llm_cfg.get("model") or "").strip(),
        "api_key": api_key,
        "disable_thinking": bool(llm_cfg.get("disable_thinking", False)),
        "max_tokens": int(llm_cfg.get("max_tokens") or 4096),
    }
    return vault_paths, runtime


def _build_services_and_catalog(vault_paths: dict[str, Path]) -> tuple[dict[str, KBService], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    services: dict[str, KBService] = {}
    catalog: list[dict[str, Any]] = []
    vault_meta: dict[str, dict[str, Any]] = {}
    for vid, vp in vault_paths.items():
        cfg = VaultConfig.load(vp)
        svc = KBService(vp)
        st = svc.tool_status()
        services[vid] = svc
        vault_meta[vid] = {
            "id": vid,
            "name": cfg.name or vid,
            "kind": "local",
            "sensitive": bool(cfg.sensitive),
            "llm_egress": "allow",
        }
        catalog.append(
            {
                "id": vid,
                "name": cfg.name or vid,
                "docs": int(st.get("docs") or 0),
                "domain_profile": dict(getattr(cfg, "domain_profile", None) or {}),
                "manual_description": "",
            }
        )
    return services, catalog, vault_meta


def _run_agent_once(
    *,
    question: str,
    services: dict[str, KBService],
    vault_catalog: list[dict[str, Any]],
    vault_meta: dict[str, dict[str, Any]],
    llm_runtime: dict[str, Any],
    meter: _MeteringState,
    history: list[dict[str, Any]] | None = None,
    eval_mode: str = "fast",
) -> dict[str, Any]:
    """Run one turn of agent_answer or deep_research_answer and capture traces, citations, tokens, latency."""
    principal = Principal(uid="eval-admin", groups=("admin",), allowed_vaults=("*",))
    pool = EvidencePool()
    tool_events: list[dict[str, Any]] = []

    def _local_ctx(vid: str, query: str, focus_terms: list[str] | None, max_tokens: int) -> dict[str, Any]:
        svc = services[vid]
        args: dict[str, Any] = {"question": query, "max_tokens": int(max_tokens)}
        if focus_terms:
            args["focus_terms"] = list(focus_terms)
        return svc.tool_context(args, principal=principal)

    def _local_read(
        vid: str,
        source: str,
        start_line: int | None,
        end_line: int | None,
        page_num: int | None,
        mode: str,
    ) -> dict[str, Any]:
        svc = services[vid]
        args: dict[str, Any] = {"source": source, "mode": mode}
        if mode == "lines":
            if page_num is not None:
                args["page_num"] = int(page_num)
            else:
                # Pass canonical `start`/`end` expected by KBService.tool_read._normalize_line_range
                if start_line is not None:
                    args["start"] = int(start_line)
                if end_line is not None:
                    args["end"] = int(end_line)
        return svc.tool_read(args, principal=principal)

    executor = AgentToolExecutor(
        pool=pool,
        vault_meta=vault_meta,
        force_omit_query=False,
        local_context_fn=_local_ctx,
        local_read_fn=_local_read,
    )

    meter.reset()
    t0 = time.monotonic()
    chunks: list[str] = []
    latest_citations: list[dict[str, Any]] = []
    done_meta: dict[str, Any] = {}
    error_msg = ""

    if eval_mode == "deep_research":
        stream_iter = deep_research_answer(
            question=question,
            vault_catalog=vault_catalog,
            execute_tool=executor.execute,
            fallback_retrieve_all=executor.fallback_retrieve_all,
            prepare_tool=executor.prepare_call,
            commit_tool=executor.commit_call,
            get_evidence_snapshot=pool.snapshot,
            history=history,
            llm_runtime=llm_runtime,
        )
    else:
        stream_iter = agent_answer(
            question=question,
            vault_catalog=vault_catalog,
            execute_tool=executor.execute,
            fallback_retrieve_all=executor.fallback_retrieve_all,
            prepare_tool=executor.prepare_call,
            commit_tool=executor.commit_call,
            get_evidence_snapshot=pool.snapshot,
            history=history,
            llm_runtime=llm_runtime,
            tool_support_cache=ToolSupportCache(),
        )

    for ev_name, payload in stream_iter:
        if ev_name == "tool" and isinstance(payload, dict) and payload.get("status") not in {"running", "note"}:
            tool_events.append(dict(payload))
        elif ev_name == "evidence" and isinstance(payload, dict) and isinstance(payload.get("citations"), list):
            latest_citations = [dict(c) for c in payload["citations"] if isinstance(c, dict)]
        elif ev_name == "reset_delta":
            chunks.clear()
        elif ev_name == "delta":
            chunks.append(str(payload))
        elif ev_name == "done" and isinstance(payload, dict):
            done_meta = dict(payload)
        elif ev_name == "error":
            error_msg = str(payload.get("error") if isinstance(payload, dict) else payload)

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    snap_cits, _ = pool.snapshot()
    cits = snap_cits or latest_citations
    llm_calls = meter.snapshot_and_reset()

    actual_in_list = [c["prompt_tokens"] for c in llm_calls if c.get("prompt_tokens") is not None]
    est_in_sum = sum(int(c.get("est_prompt_tokens") or 0) for c in llm_calls)
    actual_in_sum = sum(int(x) for x in actual_in_list) if len(actual_in_list) == len(llm_calls) and llm_calls else None
    cum_input_tokens = actual_in_sum if actual_in_sum is not None else est_in_sum

    first_vault = ""
    queried_vaults: list[str] = []
    for ev in tool_events:
        v = str(ev.get("vault") or "").strip()
        if v:
            if not first_vault:
                first_vault = v
            if v not in queried_vaults:
                queried_vaults.append(v)

    read_calls = sum(1 for ev in tool_events if ev.get("tool") == "kb_read" and ev.get("status") == "done")
    return {
        "answer": "".join(chunks),
        "citations": cits,
        "tool_trace": tool_events,
        "first_tool_vault": first_vault,
        "queried_vaults": queried_vaults,
        "kb_read_count": read_calls,
        "rounds": int(done_meta.get("rounds") or 0),
        "tool_calls": int(done_meta.get("tool_calls") or len(tool_events)),
        "retrieval_mode": str(done_meta.get("retrieval_mode") or ""),
        "elapsed_ms": elapsed_ms,
        "cum_input_tokens": cum_input_tokens,
        "actual_input_tokens": actual_in_sum,
        "est_input_tokens": est_in_sum,
        "llm_call_count": len(llm_calls),
        "error": error_msg,
    }


def _run_v0523_once(
    *,
    question: str,
    vault_id: str,
    services: dict[str, KBService],
    llm_runtime: dict[str, Any],
    meter: _MeteringState,
) -> dict[str, Any]:
    """Run v0.5.23 single-vault two-step Ask (context_engine.build + assistant.answer)."""
    svc = services[vault_id]
    principal = Principal(uid="eval-admin", groups=("admin",), allowed_vaults=("*",))

    def _retrieve(q: str, ext: list[str] | None) -> dict[str, Any]:
        snap = svc._get_snapshot()
        return svc.context_engine.build(
            snap,
            q,
            expanded_terms=ext,
            principal=principal,
            resolve_mirror_fn=lambda s, r: svc._resolve_mirror_jailed(snap, s, r),
            exclude_patterns=svc.exclude_patterns,
            include_debug=True,
        )

    meter.reset()
    t0 = time.monotonic()
    chunks: list[str] = []
    citations: list[dict[str, Any]] = []
    error_msg = ""

    for ev_name, payload in v0523_answer(
        retrieve_fn=_retrieve,
        question=question,
        llm_runtime=llm_runtime,
    ):
        if ev_name == "evidence" and isinstance(payload, dict):
            citations = [dict(c) for c in (payload.get("citations") or []) if isinstance(c, dict)]
        elif ev_name == "delta":
            chunks.append(str(payload))
        elif ev_name == "error":
            error_msg = str(payload)

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    llm_calls = meter.snapshot_and_reset()
    actual_in_list = [c["prompt_tokens"] for c in llm_calls if c.get("prompt_tokens") is not None]
    est_in_sum = sum(int(c.get("est_prompt_tokens") or 0) for c in llm_calls)
    actual_in_sum = sum(int(x) for x in actual_in_list) if len(actual_in_list) == len(llm_calls) and llm_calls else None
    return {
        "vault_id": vault_id,
        "answer": "".join(chunks),
        "citations": citations,
        "elapsed_ms": elapsed_ms,
        "cum_input_tokens": actual_in_sum if actual_in_sum is not None else est_in_sum,
        "error": error_msg,
    }


def _fetch_source_passage(
    services: dict[str, KBService],
    vault_id: str,
    citation: dict[str, Any],
) -> str:
    """Read ground-truth source lines around citation for G12 sentence-by-sentence audit."""
    svc = services.get(vault_id)
    if svc is None:
        return ""
    src = str(citation.get("source") or "").strip()
    if not src:
        return ""
    ls = citation.get("line_start")
    le = citation.get("line_end")
    pn = citation.get("page_num")
    principal = Principal(uid="eval-admin", groups=("admin",), allowed_vaults=("*",))
    if ls is not None:
        start = max(1, int(ls) - 3)
        end = max(start + 20, int(le or ls) + 5)
        res = svc.tool_read({"source": src, "mode": "lines", "start": start, "end": end}, principal=principal)
        return str(res.get("text") or "")[:1800]
    if pn is not None:
        res = svc.tool_read({"source": src, "mode": "lines", "page_num": int(pn)}, principal=principal)
        return str(res.get("text") or "")[:1800]
    res = svc.tool_read({"source": src, "mode": "lines", "start": 1, "end": 80}, principal=principal)
    return str(res.get("text") or "")[:1800]


def _build_citation_audit_sheet(
    *,
    questions: list[dict[str, Any]],
    agent_runs: list[dict[str, Any]],
    v23_runs: list[dict[str, Any]],
    services: dict[str, KBService],
) -> dict[str, Any]:
    """Generate sentence-by-sentence G12 audit rows for Run 1 single_vault (Agent vs v0.5.23)."""
    run1_agent = {r["id"]: r for r in agent_runs if r["run"] == 1}
    run1_v23 = {r["id"]: r for r in v23_runs if r["run"] == 1}
    rows: list[dict[str, Any]] = []

    for q in questions:
        if q["category"] != "single_vault":
            continue
        qid = q["id"]
        default_vid = (q.get("expected_first_vaults") or ["wiki"])[0]
        for system_name, rec in (("v0524_agent", run1_agent.get(qid)), ("v0523_baseline", run1_v23.get(qid))):
            if not rec:
                continue
            cits = {int(c["n"]): c for c in (rec.get("citations") or []) if isinstance(c, dict) and c.get("n")}
            sents = _extract_sentences(rec.get("answer") or "")
            for s_idx, sent in enumerate(sents, start=1):
                cited_nums = [int(m.group(1)) for m in _CITE_TAG_RE.finditer(sent)]
                cited_details = []
                for cn in cited_nums:
                    cobj = cits.get(cn)
                    if not cobj:
                        cited_details.append({"n": cn, "valid": False, "source": "", "passage": ""})
                        continue
                    vid = str(cobj.get("vault_id") or default_vid)
                    passage = _fetch_source_passage(services, vid, cobj)
                    cited_details.append(
                        {
                            "n": cn,
                            "valid": True,
                            "vault_id": vid,
                            "source": cobj.get("source"),
                            "line_start": cobj.get("line_start"),
                            "line_end": cobj.get("line_end"),
                            "snippet": str(cobj.get("snippet") or "")[:400],
                            "source_passage": passage,
                        }
                    )
                # Programmatic hint: has >=1 valid citation AND key content tokens overlap snippet/passage
                has_valid_cite = any(d["valid"] for d in cited_details)
                combined_src = "\n".join((d.get("snippet") or "") + "\n" + (d.get("source_passage") or "") for d in cited_details).lower()
                tokens = re.findall(r"[A-Za-z0-9_.+-]{2,}|[\u4e00-\u9fff]{2,}", _CITE_TAG_RE.sub("", sent).lower())
                overlap = sum(1 for tok in tokens if tok in combined_src) if tokens else 0
                prog_hint = bool(has_valid_cite and (not tokens or overlap / max(1, len(tokens)) >= 0.35))
                rows.append(
                    {
                        "question_id": qid,
                        "system": system_name,
                        "sentence_idx": s_idx,
                        "sentence": sent,
                        "cited_nums": cited_nums,
                        "cited_details": cited_details,
                        "programmatic_hint_supported": prog_hint,
                        "verified_supported": None,
                    }
                )

    return {
        "total_sentences": len(rows),
        "rows": rows,
    }


def _compute_metrics(
    *,
    questions: list[dict[str, Any]],
    agent_runs: list[dict[str, Any]],
    v23_runs: list[dict[str, Any]],
    eval_mode: str = "fast",
    vault_catalog: list[dict[str, Any]] | None = None,
    baseline_json: str = "",
) -> dict[str, Any]:
    qmap = {q["id"]: q for q in questions}

    # G11: first tool call routing hit rate (in deep_research mode, Stage 2 fans out across target_vaults)
    route_hits_ans = 0
    route_tot_ans = 0
    route_hits_all = 0
    route_tot_all = 0
    strict_first_hits_ans = 0
    unans_refused = 0
    unans_tot = 0
    unans_strict_fixed = 0

    oob_agent_total = 0
    oob_v23_total = 0
    forced_turns = 0
    total_turns = 0

    def _turn_route_hit(turn: dict[str, Any], expected_vaults: list[str]) -> tuple[bool, bool]:
        exp_set = set(expected_vaults)
        strict_hit = turn.get("first_tool_vault") in exp_set
        if eval_mode == "deep_research":
            q_set = set(turn.get("queried_vaults") or [])
            return (bool(exp_set) and exp_set.issubset(q_set)), strict_hit
        return strict_hit, strict_hit

    for r in agent_runs:
        q = qmap[r["id"]]
        total_turns += 1
        if r.get("retrieval_mode") == "agent_forced":
            forced_turns += 1
        oob_agent_total += len(_check_out_of_bounds_cites(r.get("answer") or "", r.get("citations") or []))
        if isinstance(r.get("followup"), dict):
            total_turns += 1
            if r["followup"].get("retrieval_mode") == "agent_forced":
                forced_turns += 1
            oob_agent_total += len(
                _check_out_of_bounds_cites(
                    r["followup"].get("answer") or "",
                    r["followup"].get("citations") or [],
                )
            )
        if q["category"] == "unanswerable":
            unans_tot += 1
            ans_txt = r.get("answer") or ""
            if _is_refusal_answer(ans_txt):
                unans_refused += 1
            if FIXED_NO_HIT_TEXT in ans_txt:
                unans_strict_fixed += 1
            route_tot_all += 1
            hit, _ = _turn_route_hit(r, list(q.get("expected_first_vaults") or []))
            if hit:
                route_hits_all += 1
        else:
            route_tot_ans += 1
            route_tot_all += 1
            hit, strict_hit = _turn_route_hit(r, list(q.get("expected_first_vaults") or []))
            if hit:
                route_hits_ans += 1
                route_hits_all += 1
            if strict_hit:
                strict_first_hits_ans += 1
            if q["category"] == "multi_turn" and q.get("followup_expected_vaults") and r.get("followup"):
                route_tot_ans += 1
                route_tot_all += 1
                f_hit, f_strict = _turn_route_hit(r["followup"], list(q["followup_expected_vaults"]))
                if f_hit:
                    route_hits_ans += 1
                    route_hits_all += 1
                if f_strict:
                    strict_first_hits_ans += 1

    for r in v23_runs:
        oob_v23_total += len(_check_out_of_bounds_cites(r.get("answer") or "", r.get("citations") or []))

    # G13: Multi-hop accuracy (Agent vs v0.5.23)
    mh_agent_scores: list[float] = []
    mh_agent_full = 0
    mh_agent_tot = 0
    mh_agent_kb_read_used = 0
    for r in agent_runs:
        q = qmap[r["id"]]
        if q["category"] != "multi_hop":
            continue
        mh_agent_tot += 1
        hit_cnt, kw_cnt, _ = _check_keywords(r.get("answer") or "", q.get("expected_keywords") or [])
        mh_agent_scores.append(hit_cnt / max(1, kw_cnt))
        if hit_cnt == kw_cnt:
            mh_agent_full += 1
        if int(r.get("kb_read_count") or 0) > 0:
            mh_agent_kb_read_used += 1

    mh_v23_scores: list[float] = []
    mh_v23_full = 0
    mh_v23_tot = 0
    for r in v23_runs:
        q = qmap[r["id"]]
        if q["category"] != "multi_hop":
            continue
        mh_v23_tot += 1
        hit_cnt, kw_cnt, _ = _check_keywords(r.get("answer") or "", q.get("expected_keywords") or [])
        mh_v23_scores.append(hit_cnt / max(1, kw_cnt))
        if hit_cnt == kw_cnt:
            mh_v23_full += 1

    # G14: Per-question median across N runs (for input tokens & latency)
    by_qid: dict[str, list[dict[str, Any]]] = {}
    for r in agent_runs:
        by_qid.setdefault(r["id"], []).append(r)

    per_q_med_tokens: list[float] = []
    per_q_med_latency_ms: list[float] = []
    all_turn_tokens: list[float] = []
    all_turn_latencies: list[float] = []

    for qid, grp in by_qid.items():
        toks = [float(x["cum_input_tokens"]) for x in grp]
        lats = [float(x["elapsed_ms"]) for x in grp]
        per_q_med_tokens.append(statistics.median(toks))
        per_q_med_latency_ms.append(statistics.median(lats))
        all_turn_tokens.extend(toks)
        all_turn_latencies.extend(lats)
        # Also include followup turns in all_turn metrics
        for x in grp:
            if x.get("followup"):
                all_turn_tokens.append(float(x["followup"]["cum_input_tokens"]))
                all_turn_latencies.append(float(x["followup"]["elapsed_ms"]))

    med_cum_tokens = statistics.median(per_q_med_tokens) if per_q_med_tokens else 0.0
    p50_latency_sec = _percentile(per_q_med_latency_ms, 50.0) / 1000.0
    p90_latency_sec = _percentile(per_q_med_latency_ms, 90.0) / 1000.0

    # Keyword hit across categories for diagnostic summary
    cat_kw_summary: dict[str, dict[str, Any]] = {}
    for cat in ("single_vault", "cross_vault", "multi_turn", "multi_hop"):
        rows = [r for r in agent_runs if qmap[r["id"]]["category"] == cat]
        ratios: list[float] = []
        full_pass = 0
        for r in rows:
            q = qmap[r["id"]]
            target_text = (r.get("followup") or r).get("answer") or ""
            hc, kc, _ = _check_keywords(target_text, q.get("expected_keywords") or [])
            ratios.append(hc / max(1, kc))
            if hc == kc:
                full_pass += 1
        cat_kw_summary[cat] = {
            "runs": len(rows),
            "mean_keyword_recall": round(statistics.mean(ratios), 4) if ratios else 0.0,
            "full_keyword_pass": f"{full_pass}/{len(rows)}",
        }

    g11_rate = round(route_hits_ans / max(1, route_tot_ans), 4)
    inline_stats = _compute_inline_cite_stats(qmap, agent_runs)
    inline_rate = inline_stats["rate"]
    forced_rate = round(forced_turns / max(1, total_turns), 4)
    prompt_stats = _compute_prompt_delta(vault_catalog or [], baseline_json_path=baseline_json)
    composite_score = round(0.45 * g11_rate + 0.35 * inline_rate + 0.20 * (1.0 - forced_rate), 4)

    return {
        "eval_mode": eval_mode,
        "g11_first_call_hit_rate": g11_rate,
        "inline_cite_rate": inline_rate,
        "agent_forced_rate": forced_rate,
        "oob_cites": oob_agent_total,
        "prompt_delta": prompt_stats["prompt_delta"],
        "agent_system_prompt_tokens": prompt_stats["agent_system_prompt_tokens"],
        "static_system_prompt_tokens": prompt_stats["static_system_prompt_tokens"],
        "composite_qa_score": composite_score,
        "agent_forced_count": forced_turns,
        "agent_total_turns": total_turns,
        "inline_cite_diagnostics": inline_stats,
        "g11_routing_answerable": {
            "hits": route_hits_ans,
            "strict_first_tool_hits": strict_first_hits_ans,
            "total": route_tot_ans,
            "rate": g11_rate,
            "pass_ge_85pct": (route_hits_ans / max(1, route_tot_ans)) >= 0.85,
        },
        "g11_routing_all": {
            "hits": route_hits_all,
            "total": route_tot_all,
            "rate": round(route_hits_all / max(1, route_tot_all), 4),
        },
        "g11_unanswerable_refusal": {
            "refused": unans_refused,
            "strict_fixed_sentence": unans_strict_fixed,
            "total": unans_tot,
            "rate": round(unans_refused / max(1, unans_tot), 4),
            "pass_ge_75pct": (unans_refused / max(1, unans_tot)) >= 0.75,
        },
        "g12_out_of_bounds_citations": {
            "agent": oob_agent_total,
            "v0523": oob_v23_total,
        },
        "g13_multihop": {
            "agent_mean_keyword_recall": round(statistics.mean(mh_agent_scores), 4) if mh_agent_scores else 0.0,
            "agent_full_pass": f"{mh_agent_full}/{mh_agent_tot}",
            "agent_kb_read_used": f"{mh_agent_kb_read_used}/{mh_agent_tot}",
            "v0523_mean_keyword_recall": round(statistics.mean(mh_v23_scores), 4) if mh_v23_scores else 0.0,
            "v0523_full_pass": f"{mh_v23_full}/{mh_v23_tot}",
        },
        "g14_cost_and_latency": {
            "median_cum_input_tokens_per_q": round(med_cum_tokens, 1),
            "median_cum_input_tokens_all_turns": round(statistics.median(all_turn_tokens), 1) if all_turn_tokens else 0.0,
            "p50_latency_sec_per_q": round(p50_latency_sec, 2),
            "p90_latency_sec_per_q": round(p90_latency_sec, 2),
            "p90_latency_sec_all_turns": round(_percentile(all_turn_latencies, 90.0) / 1000.0, 2),
            "pass_tokens_le_30k": med_cum_tokens <= 30_000,
            "pass_p90_le_90s": p90_latency_sec <= 90.0,
        },
        "category_keyword_diagnostics": cat_kw_summary,
    }


_SENSITIVE_SOURCE_MARKERS = ("个人身份信息", "个体户", "摩托车保险", "体检", "保单", "身份证")


def _scrub_sensitive_citations_in_rows(rows: list[dict[str, Any]]) -> None:
    """Redact snippets/paths of sensitive personal docs if surfaced by unanswerable/broad queries."""
    for row in rows:
        for key in ("citations",):
            cits = row.get(key)
            if isinstance(cits, list):
                for c in cits:
                    if not isinstance(c, dict):
                        continue
                    src = str(c.get("source") or "")
                    if any(m in src for m in _SENSITIVE_SOURCE_MARKERS):
                        c["source"] = "[REDACTED_PERSONAL_SOURCE]"
                        c["heading"] = ""
                        c["snippet"] = "[REDACTED]"
        if isinstance(row.get("followup"), dict):
            _scrub_sensitive_citations_in_rows([row["followup"]])


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluation suite for wiki-context Cross-Vault Agent & Deep Research")
    parser.add_argument("--dataset", default=str(Path(__file__).with_name("assistant_eval_40q.json")))
    parser.add_argument("--expected-count", type=int, default=0, help="Expected question count (0 = validate non-empty dataset length)")
    parser.add_argument("--mode", choices=("fast", "deep_research"), default="fast", help="Agent mode: fast or deep_research")
    parser.add_argument("--baseline-json", default="", help="Optional baseline output JSON for prompt_delta comparison")
    mode_grp = parser.add_mutually_exclusive_group(required=True)
    mode_grp.add_argument("--dry-run", action="store_true", help="Offline deterministic mock-LLM & temp vaults smoke run")
    mode_grp.add_argument("--live", action="store_true", help="Live run against DeepSeek config & local vaults")
    parser.add_argument("--runs", type=int, default=3, help="Number of repeated runs per question (default: 3)")
    parser.add_argument("--output-json", default="", help="Path to write full JSON results")
    parser.add_argument("--audit-sheet", default="", help="Path to write G12 sentence-by-sentence citation audit JSON")
    args = parser.parse_args()

    dataset = json.loads(Path(args.dataset).read_text(encoding="utf-8"))
    questions: list[dict[str, Any]] = list(dataset["questions"])
    if int(args.expected_count) > 0:
        assert len(questions) == int(args.expected_count), (
            f"Expected {args.expected_count} questions, got {len(questions)}"
        )
    assert len(questions) > 0, "Dataset must contain at least 1 question"

    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    mock_srv: ThreadingHTTPServer | None = None
    proxy_srv: ThreadingHTTPServer | None = None
    services: dict[str, KBService] = {}
    meter = _MeteringState()

    try:
        if args.dry_run:
            tmp_ctx = tempfile.TemporaryDirectory()
            vault_paths = _build_dry_run_vaults(Path(tmp_ctx.name), questions)
            q_lookup: dict[str, dict[str, Any]] = {}
            for q in questions:
                q_lookup[q["question"]] = q
                if q.get("followup_question"):
                    fq = dict(q)
                    fq["_is_followup"] = True
                    q_lookup[q["followup_question"]] = fq
            mock_srv, mock_url = _start_mock_openai_server(q_lookup)
            proxy_srv, proxy_root = _start_metering_proxy(
                upstream_base_url=mock_url,
                upstream_api_key="mock-key",
                inject_stream_options=False,
                meter=meter,
            )
            llm_rt = {
                "protocol": "openai",
                "base_url": f"{proxy_root}/v1",
                "model": "mock-eval-v0524",
                "api_key": "proxy-local",
                "disable_thinking": True,
                "max_tokens": 4096,
            }
        else:
            vault_paths, real_rt = _load_live_config()
            if len(vault_paths) < 3:
                raise RuntimeError(f"Expected 3 local vaults, found {list(vault_paths.keys())}")
            if not real_rt["base_url"] or not real_rt["model"] or not real_rt["api_key"]:
                raise RuntimeError("Missing live DeepSeek base_url, model, or api_key in ~/.wiki-context")
            proxy_srv, proxy_root = _start_metering_proxy(
                upstream_base_url=real_rt["base_url"],
                upstream_api_key=real_rt["api_key"],
                inject_stream_options=True,
                meter=meter,
            )
            llm_rt = {
                "protocol": real_rt["protocol"],
                "base_url": f"{proxy_root}/v1",
                "model": real_rt["model"],
                "api_key": "proxy-local",
                "disable_thinking": real_rt["disable_thinking"],
                "max_tokens": real_rt["max_tokens"],
            }

        services, vault_catalog, vault_meta = _build_services_and_catalog(vault_paths)
        agent_runs: list[dict[str, Any]] = []
        v23_runs: list[dict[str, Any]] = []

        n_runs = max(1, int(args.runs))
        mode_label = "deep_research" if args.mode == "deep_research" else "v0.5.24 Agent"
        for run_idx in range(1, n_runs + 1):
            print(f"[Run {run_idx}/{n_runs}] Running {mode_label} on {len(questions)} questions...", flush=True)
            for q in questions:
                res1 = _run_agent_once(
                    question=q["question"],
                    services=services,
                    vault_catalog=vault_catalog,
                    vault_meta=vault_meta,
                    llm_runtime=llm_rt,
                    meter=meter,
                    eval_mode=args.mode,
                )
                row = {"run": run_idx, "id": q["id"], "category": q["category"], **res1}
                if q["category"] == "multi_turn" and q.get("followup_question"):
                    hist = [
                        {
                            "q": q["question"],
                            "a": res1["answer"],
                            "citations": res1["citations"],
                        }
                    ]
                    res2 = _run_agent_once(
                        question=q["followup_question"],
                        services=services,
                        vault_catalog=vault_catalog,
                        vault_meta=vault_meta,
                        llm_runtime=llm_rt,
                        meter=meter,
                        history=hist,
                        eval_mode=args.mode,
                    )
                    row["followup"] = res2
                agent_runs.append(row)
                if args.live:
                    print(
                        f"  {q['id']} ({q['category']}): first={row['first_tool_vault']} "
                        f"reads={row['kb_read_count']} in_tok={row['cum_input_tokens']} "
                        f"ms={row['elapsed_ms']} err={row['error'] or '-'}",
                        flush=True,
                    )

            baseline_qs = [q for q in questions if q["category"] in {"single_vault", "multi_hop"}]
            print(f"[Run {run_idx}/{n_runs}] Running v0.5.23 two-step baseline on {len(baseline_qs)} questions...", flush=True)
            for q in baseline_qs:
                target_vid = (q.get("expected_first_vaults") or ["wiki"])[0]
                b_res = _run_v0523_once(
                    question=q["question"],
                    vault_id=target_vid,
                    services=services,
                    llm_runtime=llm_rt,
                    meter=meter,
                )
                v23_runs.append({"run": run_idx, "id": q["id"], "category": q["category"], **b_res})

        metrics = _compute_metrics(
            questions=questions,
            agent_runs=agent_runs,
            v23_runs=v23_runs,
            eval_mode=args.mode,
            vault_catalog=vault_catalog,
            baseline_json=args.baseline_json,
        )
        audit_sheet = _build_citation_audit_sheet(
            questions=questions,
            agent_runs=agent_runs,
            v23_runs=v23_runs,
            services=services,
        )

        _scrub_sensitive_citations_in_rows(agent_runs)
        _scrub_sensitive_citations_in_rows(v23_runs)

        output_payload = {
            "mode": "dry_run" if args.dry_run else "live",
            "eval_mode": args.mode,
            "model": llm_rt["model"],
            "runs": n_runs,
            "question_count": len(questions),
            "metrics": metrics,
            "agent_runs": agent_runs,
            "v23_runs": v23_runs,
        }

        if args.output_json:
            out_p = Path(args.output_json)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(output_payload, ensure_ascii=False, indent=2), encoding="utf-8")

        if args.audit_sheet:
            aud_p = Path(args.audit_sheet)
            aud_p.parent.mkdir(parents=True, exist_ok=True)
            aud_p.write_text(json.dumps(audit_sheet, ensure_ascii=False, indent=2), encoding="utf-8")

        print("=== Step E Summary Metrics ===")
        print(json.dumps(metrics, ensure_ascii=False, indent=2))
        print(f"Citation audit rows generated: {audit_sheet['total_sentences']}")

        g11_ok = metrics["g11_routing_answerable"]["pass_ge_85pct"] and metrics["g11_unanswerable_refusal"]["pass_ge_75pct"]
        g14_ok = metrics["g14_cost_and_latency"]["pass_tokens_le_30k"] and metrics["g14_cost_and_latency"]["pass_p90_le_90s"]
        if args.dry_run:
            return 0 if (g11_ok and g14_ok and metrics["g12_out_of_bounds_citations"]["agent"] == 0) else 1
        return 0
    finally:
        for svc in services.values():
            svc.close()
        if proxy_srv is not None:
            proxy_srv.shutdown()
            proxy_srv.server_close()
        if mock_srv is not None:
            mock_srv.shutdown()
            mock_srv.server_close()
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
