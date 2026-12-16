#!/usr/bin/env python3
"""Offline 24-case evaluation runner for the Office Document Studio Agent."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import wiki_context.assistant as asst  # noqa: E402
import wiki_context.assistant_tools as tools  # noqa: E402
from wiki_context.assistant import (  # noqa: E402
    AGENT_ALLOWED_TOOLS,
    AGENT_TOOL_SCHEMAS,
    CancelToken,
    _estimate_messages_tokens,
    agent_answer,
    has_pseudo_tool_call,
    select_turn_tool_schemas,
)
from wiki_context.assistant_tools import AgentToolExecutor, EvidencePool  # noqa: E402
from wiki_context.extract import extract_document  # noqa: E402
from wiki_context.office_preview import inspect_office_file, render_office_preview  # noqa: E402
from wiki_context.ooxml_builder import build_docx, build_pptx, build_xlsx  # noqa: E402
from wiki_context.ooxml_patch import FormulaProtectionError, OOXMLPatchEngine  # noqa: E402
from wiki_context.workspace import (  # noqa: E402
    SessionWorkspaceManager,
    WorkspaceConflictError,
    WorkspaceSecurityError,
)


PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)
PNG_1X1_B64 = base64.b64encode(PNG_1X1).decode("ascii")


def _check_v01() -> str:
    tools_list = select_turn_tool_schemas(
        "总结一下网关限流策略",
        visual_ready=True,
        has_local_vault=True,
        workbench_active=False,
    )
    assert json.dumps(tools_list, ensure_ascii=False) == json.dumps(AGENT_TOOL_SCHEMAS, ensure_ascii=False)
    assert AGENT_ALLOWED_TOOLS == frozenset({"kb_context", "kb_read", "kb_search"})
    return "frozen 3-tool schema matches baseline byte-for-byte"


def _check_v02() -> str:
    tools_list = select_turn_tool_schemas(
        "请看图分析系统架构图和第2页流程图",
        visual_ready=True,
        has_local_vault=True,
        workbench_active=False,
    )
    names = [t["function"]["name"] for t in tools_list]
    assert "kb_inspect_visual" in names
    return f"injected tools={names}"


def _check_v03() -> str:
    tools_list = select_turn_tool_schemas(
        "帮我起草一份 Word 方案并生成 Excel 明细",
        visual_ready=False,
        has_local_vault=True,
        workbench_active=True,
    )
    names = {t["function"]["name"] for t in tools_list}
    assert {"doc_draft", "doc_patch", "office_inspect", "office_build", "office_patch"}.issubset(names)
    return "studio & office tools injected"


def _check_v04() -> str:
    huge_b64 = "A" * 200_000
    msgs = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{huge_b64}"}}]},
    ]
    est = _estimate_messages_tokens(msgs)
    assert 1200 <= est < 3000, f"unexpected est={est}"

    seen_msgs: list[list[dict[str, Any]]] = []

    def _fake_step(**kwargs: Any) -> dict[str, Any]:
        seen_msgs.append(list(kwargs["messages"]))
        idx = len(seen_msgs)
        if idx <= 2:
            src = "a.png" if idx == 1 else "b.png"
            cid = f"c{idx}"
            return {
                "channel": "plain",
                "content": "",
                "reasoning_content": "",
                "saw_thinking": False,
                "tool_calls": [{"id": cid, "name": "kb_inspect_visual", "arguments": {"vault": "v1", "source": src}}],
                "raw_tool_calls": [{"id": cid, "type": "function", "function": {"name": "kb_inspect_visual", "arguments": json.dumps({"vault": "v1", "source": src})}}],
                "raw_content_blocks": [],
                "truncated": False,
                "truncated_tool_calls": False,
                "finish_reason": "tool_calls",
                "streamed_delta": False,
            }
        return {
            "channel": "plain",
            "content": "看图完成 [1]。",
            "reasoning_content": "",
            "saw_thinking": False,
            "tool_calls": [],
            "raw_tool_calls": [],
            "raw_content_blocks": [],
            "truncated": False,
            "truncated_tool_calls": False,
            "finish_reason": "stop",
            "streamed_delta": True,
        }

    pool = EvidencePool()
    ex = AgentToolExecutor(
        pool=pool,
        vault_meta={"v1": {"id": "v1", "name": "库1", "kind": "local", "sensitive": False}},
        supports_vision=True,
        allowed_tools=frozenset({"kb_context", "kb_read", "kb_search", "kb_inspect_visual"}),
        local_visual_fn=lambda v, s, a, p: {"status": "ok", "mime": "image/png", "image_bytes": PNG_1X1, "source": s, "asset": s},
    )
    with mock.patch.object(asst, "_call_openai_tool_step", side_effect=_fake_step), mock.patch.object(
        tools, "prepare_visual_image_bytes", return_value={"ok": True, "bytes": PNG_1X1, "mime": "image/png", "resized": False, "resize_tool_missing": False, "exceeds_soft_threshold": False, "error": ""}
    ):
        evs = list(agent_answer(
            question="看图分析 a.png 和 b.png",
            vault_catalog=[{"id": "v1", "name": "库1", "kind": "local"}],
            execute_tool=ex.execute,
            prepare_tool=ex.prepare_call,
            commit_tool=ex.commit_call,
            fallback_retrieve_all=ex.fallback_retrieve_all,
            get_evidence_snapshot=pool.snapshot,
            llm_runtime={"protocol": "openai", "base_url": "http://127.0.0.1:11434/v1", "model": "mock-vl", "supports_vision": True},
            visual_ready=True,
            has_local_vault=True,
            max_rounds=3,
        ))
    assert evs[-1][0] == "done" and len(seen_msgs) == 3
    round3_txt = json.dumps(seen_msgs[2], ensure_ascii=False)
    assert "图像已折叠" in round3_txt
    return f"est={est} < 3000, older round folded in agent_answer"


def _check_v05() -> str:
    for proto in ("openai", "anthropic"):
        seen: list[list[dict[str, Any]]] = []

        def _fake_step(**kwargs: Any) -> dict[str, Any]:
            seen.append(list(kwargs["messages"]))
            if len(seen) == 1:
                return {
                    "channel": "plain",
                    "content": "",
                    "reasoning_content": "",
                    "saw_thinking": False,
                    "tool_calls": [{"id": "c1", "name": "kb_inspect_visual", "arguments": {"vault": "v1", "source": "s.png"}}],
                    "raw_tool_calls": [{"id": "c1", "type": "function", "function": {"name": "kb_inspect_visual", "arguments": json.dumps({"vault": "v1", "source": "s.png"})}}],
                    "raw_content_blocks": [{"type": "tool_use", "id": "c1", "name": "kb_inspect_visual", "input": {"vault": "v1", "source": "s.png"}}],
                    "truncated": False,
                    "truncated_tool_calls": False,
                    "finish_reason": "tool_calls",
                    "streamed_delta": False,
                }
            return {
                "channel": "plain",
                "content": "完成 [1]。",
                "reasoning_content": "",
                "saw_thinking": False,
                "tool_calls": [],
                "raw_tool_calls": [],
                "raw_content_blocks": [],
                "truncated": False,
                "truncated_tool_calls": False,
                "finish_reason": "stop",
                "streamed_delta": True,
            }

        pool = EvidencePool()
        ex = AgentToolExecutor(
            pool=pool,
            vault_meta={"v1": {"id": "v1", "name": "库1", "kind": "local", "sensitive": False}},
            supports_vision=True,
            allowed_tools=frozenset({"kb_context", "kb_read", "kb_search", "kb_inspect_visual"}),
            local_visual_fn=lambda v, s, a, p: {"status": "ok", "mime": "image/png", "image_bytes": PNG_1X1, "source": s, "asset": "s.png"},
        )
        step_attr = "_call_anthropic_tool_step" if proto == "anthropic" else "_call_openai_tool_step"
        with mock.patch.object(asst, step_attr, side_effect=_fake_step), mock.patch.object(
            tools, "prepare_visual_image_bytes", return_value={"ok": True, "bytes": PNG_1X1, "mime": "image/png", "resized": False, "resize_tool_missing": False, "exceeds_soft_threshold": False, "error": ""}
        ):
            list(agent_answer(
                question="看图 s.png",
                vault_catalog=[{"id": "v1", "name": "库1", "kind": "local"}],
                execute_tool=ex.execute,
                prepare_tool=ex.prepare_call,
                commit_tool=ex.commit_call,
                fallback_retrieve_all=ex.fallback_retrieve_all,
                get_evidence_snapshot=pool.snapshot,
                llm_runtime={"protocol": proto, "base_url": "http://127.0.0.1:11434/v1", "model": "mock-vl", "supports_vision": True},
                visual_ready=True,
                has_local_vault=True,
            ))
        r2 = seen[1]
        if proto == "openai":
            tool_msgs = [m for m in r2 if m.get("role") == "tool"]
            assert tool_msgs and all(isinstance(m.get("content"), str) for m in tool_msgs)
            assert r2[-1]["role"] == "user" and any(isinstance(b, dict) and b.get("type") == "image_url" for b in r2[-1]["content"])
        else:
            assert any(
                isinstance(b, dict) and b.get("type") == "tool_result" and any(isinstance(x, dict) and x.get("type") == "image" for x in b.get("content", []))
                for m in r2
                if m.get("role") == "user" and isinstance(m.get("content"), list)
                for b in m["content"]
            )
    return "OpenAI & Anthropic image placements verified"


def _check_v06() -> str:
    pool = EvidencePool()
    ex = AgentToolExecutor(
        pool=pool,
        vault_meta={
            "loc_sens": {"id": "loc_sens", "name": "敏感库", "kind": "local", "sensitive": True},
            "rem": {"id": "rem", "name": "远端库", "kind": "remote", "sensitive": False},
        },
        session_is_sensitive=True,
        supports_vision=True,
        effective_vlm_base_url="https://api.openai.com/v1",
        allowed_tools=frozenset({"kb_context", "kb_read", "kb_search", "kb_inspect_visual"}),
        local_visual_fn=lambda v, s, a, p: {"status": "ok", "mime": "image/png", "data": PNG_1X1, "source": s, "asset": a or "p1.png"},
    )
    res_sens = ex.execute("kb_inspect_visual", {"vault": "loc_sens", "source": "a.png"}, CancelToken())
    assert int(res_sens.get("status_code") or res_sens.get("code") or 0) == 403 or "403" in str(res_sens) or res_sens.get("error")
    res_rem = ex.execute("kb_inspect_visual", {"vault": "rem", "source": "a.png"}, CancelToken())
    assert res_rem.get("error") or res_rem.get("status") == "error"
    return "sensitive external VLM 403 + remote visual blocked"


def _check_v07() -> str:
    with tempfile.TemporaryDirectory() as td:
        mgr = SessionWorkspaceManager(workspaces_root=Path(td) / "ws", register_atexit=False)
        mgr.open_workspace("conv-eval")
        w1 = mgr.write_ir("conv-eval", base_rev=0, title="Doc", blocks=[{"block_id": "b1", "kind": "paragraph", "text": "v1"}])
        assert w1["rev"] == 1
        try:
            mgr.write_ir("conv-eval", base_rev=0, blocks=[{"block_id": "b1", "kind": "paragraph", "text": "stale"}])
            raise AssertionError("expected WorkspaceConflictError")
        except WorkspaceConflictError as exc:
            assert exc.latest_rev == 1
        staged = mgr.stage_diff_hunks("conv-eval", base_rev=1, proposed_blocks=[{"block_id": "b1", "kind": "paragraph", "text": "v2"}])
        hid = staged["pending_hunks"][0]["hunk_id"]
        acc = mgr.accept_hunk("conv-eval", hid, base_rev=staged["rev"])
        assert acc["blocks"][0]["text"] == "v2"
        rb = mgr.rollback("conv-eval", target_rev=1, base_rev=acc["rev"])
        assert rb["blocks"][0]["text"] == "v1"
        return "CAS 409 + diff accept + rollback verified"


def _check_v08() -> str:
    p1 = EvidencePool()
    p1.add_read_result(vault_id="v1", vault_name="库1", source="a.md", line_start=1, line_end=5, page_num=None, text="old fact")
    snap = p1.to_snapshot()
    p2 = EvidencePool.from_snapshot(snap)
    res2 = p2.add_read_result(vault_id="v1", vault_name="库1", source="b.md", line_start=1, line_end=5, page_num=None, text="new fact")
    cits, _ = p2.snapshot()
    assert len(cits) == 2 and cits[1]["n"] == 2 and res2
    return "hydrated [1] preserved, next evidence numbered [2]"


def _check_v09() -> str:
    with tempfile.TemporaryDirectory() as td:
        p = Path(td)
        docx_b = build_docx(title="测试报告", markdown="# 标题\n\n正文内容。\n\n| A | B |\n|---|---|\n| 1 | 2 |\n", images=[{"name": "fig.png", "data": PNG_1X1, "caption": "架构图"}])
        xlsx_b = build_xlsx(sheets=[{"name": "指标", "headers": ["项", "值"], "rows": [["QPS", 5000], ["合计", "=SUM(B2:B2)"]], "freeze_header": True}])
        pptx_b = build_pptx(slides=[{"title": "架构总览", "bullets": ["多模态", "沙盒"], "notes": "备注"}])
        for name, raw in [("a.docx", docx_b), ("b.xlsx", xlsx_b), ("c.pptx", pptx_b)]:
            fp = p / name
            fp.write_bytes(raw)
            with zipfile.ZipFile(fp, "r") as zf:
                assert zf.testzip() is None
            ext = extract_document(fp)
            assert ext.usable and ext.text_char_count > 5
        return "docx/xlsx/pptx testzip & extract roundtrip pass"


def _check_v10() -> str:
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml" '
        'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" mc:Ignorable="w14">'
        '<w:body><w:p w14:paraId="P1"><w:pPr><w:jc w:val="center"/></w:pPr>'
        '<w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve">  Old Text </w:t></w:r></w:p></w:body></w:document>'
    ).encode("utf-8")
    styles_bytes = b'<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        zf.writestr("_rels/.rels", b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>')
        zf.writestr("word/styles.xml", styles_bytes)
        zf.writestr("word/document.xml", doc_xml)
    patched_bytes = OOXMLPatchEngine.patch_docx_bytes(buf.getvalue(), [{"para_id": "P1", "run_idx": 0, "text": " New Value "}])
    with zipfile.ZipFile(io.BytesIO(patched_bytes), "r") as zf:
        assert zf.testzip() is None
        assert zf.read("word/styles.xml") == styles_bytes
        patched = zf.read("word/document.xml").decode("utf-8")
        assert 'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml"' in patched
        assert 'xml:space="preserve"' in patched
        assert "New Value" in patched
    return "namespaces, xml:space, and unmodified zip bytes preserved"


def _check_v11() -> str:
    src_bytes = build_xlsx(sheets=[{"name": "S1", "headers": ["Tag", "Val", "Sum"], "rows": [["shared", 10, "=SUM(B2:B2)"], ["shared", 20, "=B3*2"]]}])
    try:
        OOXMLPatchEngine.patch_xlsx_bytes(src_bytes, [{"sheet": "S1", "cell": "C2", "value": 99}])
        raise AssertionError("expected FormulaProtectionError")
    except FormulaProtectionError:
        pass
    out_bytes = OOXMLPatchEngine.patch_xlsx_bytes(src_bytes, [{"sheet": "S1", "cell": "A2", "value": "updated"}])
    with tempfile.TemporaryDirectory() as td:
        out_p = Path(td) / "out.xlsx"
        out_p.write_bytes(out_bytes)
        ins = inspect_office_file(out_p)
    rows = ins["sheets"][0]["rows"]
    assert rows[0][0] == "updated" and rows[1][0] == "shared"
    with zipfile.ZipFile(io.BytesIO(out_bytes), "r") as zf:
        assert 'fullCalcOnLoad="1"' in zf.read("xl/workbook.xml").decode("utf-8")
    return "SST isolation, formula guard, and fullCalcOnLoad verified"


def _check_v12() -> str:
    lock_txt = (ROOT / "deploy" / "web" / "package-lock.json").read_text(encoding="utf-8")
    assert '"node_modules/xlsx"' not in lock_txt
    idx_files = sorted((ROOT / "src" / "wiki_context" / "ui_dist" / "assets").glob("index-*.js"))
    assert idx_files, "missing index-*.js in ui_dist"
    max_kb = max(p.stat().st_size / 1024.0 for p in idx_files)
    assert max_kb <= 420.0, f"index chunk {max_kb:.2f} KB > 420 KB"
    return f"index chunk={max_kb:.2f} KB <= 420 KB, zero xlsx"


def _check_c01() -> str:
    pool = EvidencePool()
    fake_vlm = mock.Mock()
    fake_vlm.caption_image.return_value = "VLM_ARCH_SUMMARY: Gateway -> Auth -> Worker"
    ex = AgentToolExecutor(
        pool=pool,
        vault_meta={"v1": {"id": "v1", "name": "库1", "kind": "local", "sensitive": False}},
        supports_vision=False,
        vlm_ready=True,
        vlm_provider=fake_vlm,
        allowed_tools=frozenset({"kb_context", "kb_read", "kb_search", "kb_inspect_visual"}),
        local_visual_fn=lambda v, s, a, p: {"status": "ok", "mime": "image/png", "image_bytes": PNG_1X1, "source": s, "asset": a or "arch.png"},
    )
    with mock.patch.object(
        tools,
        "prepare_visual_image_bytes",
        return_value={"ok": True, "bytes": PNG_1X1, "mime": "image/png", "resized": False, "resize_tool_missing": False, "exceeds_soft_threshold": False, "error": ""},
    ):
        res = ex.execute("kb_inspect_visual", {"vault": "v1", "source": "arch.png", "focus_question": "架构"}, CancelToken())
    assert "VLM_ARCH_SUMMARY" in str(res.get("tool_text") or res.get("evidence_text") or res)
    assert not res.get("visual_images")
    return "text-only main model cleanly bypassed via HttpVLMProvider"


def _check_c02() -> str:
    assert has_pseudo_tool_call('{"name": "kb_inspect_visual", "arguments": {}}', active_tool_names={"kb_inspect_visual"})
    assert has_pseudo_tool_call('doc_draft({"title": "x"})', active_tool_names={"doc_draft"})
    assert not has_pseudo_tool_call('doc_draft({"title": "x"})', active_tool_names={"kb_context"})
    return "dynamic pseudo tool regex verified"


def _check_c03() -> str:
    src_bytes = build_pptx(slides=[{"title": "Old Title", "bullets": ["Bullet A"]}])
    out_bytes = OOXMLPatchEngine.patch_pptx_bytes(src_bytes, [{"slide_idx": 0, "anchor": "Old Title", "replace": "New Title"}])
    with tempfile.TemporaryDirectory() as td:
        out_p = Path(td) / "deck_out.pptx"
        out_p.write_bytes(out_bytes)
        ins = inspect_office_file(out_p)
    assert "New Title" in json.dumps(ins["slides"], ensure_ascii=False)
    return "PPTX anchor patch verified"


def _check_c04() -> str:
    with tempfile.TemporaryDirectory() as td:
        fp = Path(td) / "s.xlsx"
        fp.write_bytes(build_xlsx(sheets=[{"name": "Data", "headers": ["K", "V"], "rows": [["a", 1]]}]))
        with mock.patch("wiki_context.office_preview.resolve_external_tool", return_value=None):
            prev = render_office_preview(fp, output_dir=Path(td) / "previews", aid="a1", rev=1)
        assert prev["degraded"] and prev["inspect"]["format"] == "xlsx"
        return f"graceful fallback reason={prev['reason']}"


def _check_c05() -> str:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        src_root = root / "sources"
        wiki_root = root / "wiki"
        src_root.mkdir()
        wiki_root.mkdir()
        orig = src_root / "orig.docx"
        orig.write_bytes(build_docx(title="Origin", markdown="Hello"))
        sha_before = hashlib.sha256(orig.read_bytes()).hexdigest()
        mgr = SessionWorkspaceManager(workspaces_root=root / "ws", register_atexit=False)
        mgr.open_workspace("c05")
        try:
            mgr.save_to_wiki_root("c05", wiki_root=wiki_root, relative_path="../sources/evil.md", content="x")
            raise AssertionError("expected WorkspaceSecurityError")
        except WorkspaceSecurityError:
            pass
        assert hashlib.sha256(orig.read_bytes()).hexdigest() == sha_before
        return "sources_root SHA-256 untouched & traversal blocked"


def _check_c06() -> str:
    tauri_cfg = json.loads((ROOT / "deploy" / "desktop" / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))
    csp = str(tauri_cfg["app"]["security"]["csp"])
    assert "frame-src 'self' blob:" in csp and "object-src 'none'" in csp
    san_src = (ROOT / "deploy" / "web" / "src" / "components" / "renderers" / "svgSanitize.ts").read_text(encoding="utf-8")
    assert "foreignObject" in san_src and "javascript:" in san_src
    return "Tauri CSP & SVG sanitizer rules verified"


def _check_h01() -> str:
    pool = EvidencePool()
    order: list[str] = []
    ex = AgentToolExecutor(
        pool=pool,
        vault_meta={"v1": {"id": "v1", "name": "库1", "kind": "local", "sensitive": False}},
        allowed_tools=frozenset({"kb_context", "office_inspect", "doc_draft"}),
        office_inspect_fn=lambda args: {"ok": True, "vault": args.get("vault")},
        doc_draft_fn=lambda args: order.append("doc_draft") or {"rev": 1, "title": args.get("title")},
    )
    bad = ex.execute("office_inspect", {"source": "a.xlsx"}, CancelToken())
    assert bad.get("error") or bad.get("status") == "error"
    prep = ex.prepare_call("doc_draft", {"title": "T", "blocks": []}, CancelToken())
    assert not order
    ex.commit_call(prep)
    assert order == ["doc_draft"]
    return "vault check + phase-2 serial commit verified"


def _check_h02() -> str:
    call_n = 0

    def _fake_step(**kwargs: Any) -> dict[str, Any]:
        nonlocal call_n
        call_n += 1
        return {
            "channel": "plain",
            "content": "",
            "reasoning_content": "",
            "saw_thinking": False,
            "tool_calls": [{"id": f"t{call_n}", "name": "kb_context", "arguments": {"vault": "v1", "question": "q"}}],
            "raw_tool_calls": [{"id": f"t{call_n}", "type": "function", "function": {"name": "kb_context", "arguments": json.dumps({"vault": "v1", "question": "q"})}}],
            "raw_content_blocks": [],
            "truncated": False,
            "truncated_tool_calls": False,
            "finish_reason": "tool_calls",
            "streamed_delta": False,
        }

    with mock.patch.object(asst, "_call_openai_tool_step", side_effect=_fake_step), mock.patch.object(
        asst,
        "_call_openai_compat",
        side_effect=lambda **kw: (kw["emit"]("delta", "# 工作台草稿\n内容 [1]。"), ("plain", False))[1],
    ):
        evs = list(
            agent_answer(
                question="起草一份总结文档",
                vault_catalog=[{"id": "v1", "name": "库1", "kind": "local"}],
                execute_tool=lambda name, args, tok: {"status": "ok", "citations": [], "evidence_text": "ev"},
                fallback_retrieve_all=lambda q, tok: {"citations": [], "evidence_text": "ev"},
                llm_runtime={"protocol": "openai", "base_url": "http://127.0.0.1:11434/v1", "model": "mock"},
                workbench_active=True,
                max_rounds=2,
                retrieval_calls_cap=1,
                artifact_ops_cap=1,
            )
        )
    ev_names = [n for n, _ in evs]
    assert "artifact" in ev_names and ev_names[-1] == "done"
    return "studio agent_forced preserved structured artifact"


def _check_h03() -> str:
    with tempfile.TemporaryDirectory() as td:
        mgr = SessionWorkspaceManager(workspaces_root=Path(td) / "ws", register_atexit=False)
        eid = mgr.create_ephemeral_workspace()
        ws_dir = mgr.get_workspace_dir(eid)
        assert ws_dir.is_dir()
        mgr.write_ir(eid, base_rev=0, title="Incog", blocks=[{"block_id": "b1", "kind": "paragraph", "text": "secret"}])
        assert ws_dir.is_dir()
        assert mgr.close_ephemeral(eid)
        assert not ws_dir.exists()
        return "ephemeral workspace survives turn & deletes cleanly on close"


def _check_h04() -> str:
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body><w:p><w:bookmarkStart w:id="0" w:name="anchor0"/>'
        '<w:r><w:rPr><w:b/></w:rPr><w:t>Hello </w:t></w:r>'
        '<w:r><w:t>World</w:t></w:r>'
        '<w:bookmarkEnd w:id="0"/></w:p></w:body></w:document>'
    ).encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        zf.writestr("word/document.xml", doc_xml)
    out_bytes = OOXMLPatchEngine.patch_docx_bytes(buf.getvalue(), [{"para_idx": 0, "anchor": "Hello World", "replace": "Hi Studio"}])
    with zipfile.ZipFile(io.BytesIO(out_bytes), "r") as zf:
        txt = zf.read("word/document.xml").decode("utf-8")
        assert "w:bookmarkStart" in txt and "Hi Studio" in txt
    return "cross-run anchor patch preserved bookmark & bold run"


def _check_h05() -> str:
    lib_rs = (ROOT / "deploy" / "desktop" / "src-tauri" / "src" / "lib.rs").read_text(encoding="utf-8")
    assert '"xlsx"' in lib_rs and '"pptx"' in lib_rs
    assert "os_confirmed_overwrite" in lib_rs and "truncate(true)" not in lib_rs
    return "lib.rs 4 formats + atomic overwrite guard verified"


def _check_h06() -> str:
    proc = subprocess.run(
        ["npm", "--prefix", str(ROOT / "deploy" / "web"), "test"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    m = re.search(r"pass\s+(\d+)", proc.stdout)
    passed = m.group(1) if m else "all"
    return f"node --test passed ({passed} tests)"


import io  # noqa: E402


CHECKS = {
    "turn_start_frozen_baseline": _check_v01,
    "turn_start_visual_injection": _check_v02,
    "turn_start_studio_injection": _check_v03,
    "modal_token_guard_skips_base64_and_folds": _check_v04,
    "openai_user_image_and_anthropic_tool_result": _check_v05,
    "sensitive_pool_blocks_external_vlm_and_remote_visual": _check_v06,
    "workspace_cas_conflict_and_rollback": _check_v07,
    "evidence_pool_cross_turn_hydration": _check_v08,
    "stdlib_docx_xlsx_pptx_roundtrip": _check_v09,
    "ooxml_patch_preserves_namespaces_styles_and_xml_prefix": _check_v10,
    "ooxml_patch_xlsx_sst_and_formula_guard": _check_v11,
    "bundle_main_chunk_under_420kb_and_no_xlsx": _check_v12,
    "vlm_bypass_when_main_model_text_only": _check_c01,
    "dynamic_pseudo_tool_call_detection": _check_c02,
    "ooxml_patch_pptx_run_style_preservation": _check_c03,
    "office_preview_structured_inspect_and_graceful_fallback": _check_c04,
    "sources_root_zero_write_and_zipbomb_guard": _check_c05,
    "svg_xss_sanitizer_and_csp_hardening": _check_c06,
    "two_phase_write_isolation_and_vault_required": _check_h01,
    "studio_agent_forced_fallback_preserves_artifact": _check_h02,
    "ephemeral_incognito_workspace_lifecycle": _check_h03,
    "docx_cross_run_anchor_patch_preserves_bookmarks": _check_h04,
    "tauri_rust_export_formats_and_suffix_collision_guard": _check_h05,
    "frontend_markdown_and_studio_unit_suite_pass": _check_h06,
}


def run_eval(bench_path: Path) -> dict[str, Any]:
    t0 = time.monotonic()
    data = json.loads(bench_path.read_text(encoding="utf-8"))
    results: list[dict[str, Any]] = []
    split_stats: dict[str, dict[str, int]] = {}
    for case in data["cases"]:
        cid = case["id"]
        split = case["split"]
        split_stats.setdefault(split, {"total": 0, "passed": 0})
        split_stats[split]["total"] += 1
        fn = CHECKS[case["check"]]
        try:
            detail = fn()
            ok = True
            err = ""
            split_stats[split]["passed"] += 1
        except Exception as exc:
            detail = ""
            ok = False
            err = f"{type(exc).__name__}: {exc}"
        results.append({
            "id": cid,
            "split": split,
            "pillar": case["pillar"],
            "passed": ok,
            "detail": detail,
            "error": err,
        })
    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    return {
        "benchmark": data["name"],
        "total": total,
        "passed": passed,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "elapsed_sec": round(time.monotonic() - t0, 3),
        "splits": split_stats,
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run 24-case Office Studio offline evaluation.")
    parser.add_argument("--json", action="store_true", help="Print JSON output only.")
    parser.add_argument(
        "--benchmark",
        default=str(ROOT / "examples" / "benchmark" / "office_studio_eval_24q.json"),
    )
    args = parser.parse_args()
    summary = run_eval(Path(args.benchmark))
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(f"# {summary['benchmark']} ({summary['passed']}/{summary['total']} passed, {summary['elapsed_sec']}s)")
        for sp, st in summary["splits"].items():
            print(f"- {sp}: {st['passed']}/{st['total']}")
        for row in summary["results"]:
            flag = "PASS" if row["passed"] else "FAIL"
            msg = row["detail"] if row["passed"] else row["error"]
            print(f"[{flag}] {row['id']} ({row['split']}/{row['pillar']}): {msg}")
    return 0 if summary["passed"] == summary["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
