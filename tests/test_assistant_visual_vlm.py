"""Unit tests for Wave 1 VLM visual reading, multimodal token guard, dual-protocol injection,
two-phase write isolation, cross-turn EvidencePool hydration, and workbench dual budgets."""

from __future__ import annotations

import base64
import json
import struct
import threading
import unittest
from pathlib import Path
from unittest import mock

from wiki_context import assistant as asst
from wiki_context import assistant_tools as tools


def _make_tiny_png(width: int = 16, height: int = 16) -> bytes:
    """Create minimal valid PNG header + IHDR bytes (enough for dimension probing & base64)."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


def _sample_catalog() -> list[dict]:
    return [
        {
            "id": "v1",
            "name": "主技术库",
            "kind": "local",
            "docs": 10,
            "domain_profile": {"domain": "工程技术"},
            "supports_search": True,
        }
    ]


class TestTurnSchemasAndPseudoToolRegex(unittest.TestCase):
    def test_ordinary_text_question_returns_exact_baseline_schemas(self) -> None:
        baseline_json = json.dumps(asst.AGENT_TOOL_SCHEMAS, ensure_ascii=False)
        for q in (
            "接触网检修周期是多少",
            "请总结系统架构的核心模块与设计意图",
            "视图更新后指标有哪些变化",
        ):
            selected = asst.select_turn_tool_schemas(
                q,
                visual_ready=True,
                has_local_vault=True,
                workbench_active=False,
                explicit_visual_focus=False,
            )
            self.assertEqual(json.dumps(selected, ensure_ascii=False), baseline_json)

    def test_visual_gating_requires_visual_ready_and_local_vault(self) -> None:
        # Missing visual_ready -> no visual tool
        s1 = asst.select_turn_tool_schemas(
            "请看架构图", visual_ready=False, has_local_vault=True, explicit_visual_focus=True
        )
        self.assertEqual([t["function"]["name"] for t in s1], ["kb_context", "kb_read", "kb_search"])

        # Remote only (has_local_vault=False) -> no visual tool
        s2 = asst.select_turn_tool_schemas(
            "请看架构图", visual_ready=True, has_local_vault=False, explicit_visual_focus=True
        )
        self.assertEqual([t["function"]["name"] for t in s2], ["kb_context", "kb_read", "kb_search"])

        # Visual intent + ready + local -> injects kb_inspect_visual with 0-based page_num
        s3 = asst.select_turn_tool_schemas("请看架构图中的信号流向", visual_ready=True, has_local_vault=True)
        names3 = [t["function"]["name"] for t in s3]
        self.assertEqual(names3, ["kb_context", "kb_read", "kb_search", "kb_inspect_visual"])
        vis_props = s3[-1]["function"]["parameters"]["properties"]
        self.assertIn("0-based", vis_props["page_num"]["description"])

        # Explicit visual focus -> injects kb_inspect_visual even on short follow-up
        s4 = asst.select_turn_tool_schemas("这里写了什么", visual_ready=True, has_local_vault=True, explicit_visual_focus=True)
        self.assertIn("kb_inspect_visual", [t["function"]["name"] for t in s4])

    def test_studio_gating_on_workbench_or_office_intent(self) -> None:
        s1 = asst.select_turn_tool_schemas("请起草一份年度巡检报告并生成 docx")
        names1 = [t["function"]["name"] for t in s1]
        for expected in ("doc_draft", "doc_patch", "office_inspect", "office_build", "office_patch"):
            self.assertIn(expected, names1)

        s2 = asst.select_turn_tool_schemas("帮我整理要点", workbench_active=True)
        names2 = [t["function"]["name"] for t in s2]
        for expected in ("doc_draft", "doc_patch", "office_inspect", "office_build", "office_patch"):
            self.assertIn(expected, names2)

    def test_dynamic_pseudo_tool_regex(self) -> None:
        pat = asst._build_pseudo_tool_re(["kb_context", "kb_inspect_visual", "doc_draft"])
        self.assertIsNotNone(pat.search('{"name": "kb_inspect_visual", "arguments": {}}'))
        self.assertIsNotNone(pat.search('doc_draft(title="x")'))
        self.assertIsNone(pat.search('office_build(format="docx")'))
        self.assertTrue(
            asst.has_pseudo_tool_call(
                '调用 kb_inspect_visual(vault="v1")',
                active_tool_names=["kb_context", "kb_inspect_visual"],
            )
        )
        self.assertFalse(
            asst.has_pseudo_tool_call(
                '普通说明 office_build(x)',
                active_tool_names=["kb_context", "kb_read", "kb_search"],
            )
        )


class TestMultimodalTokenGuardAndEvidencePool(unittest.TestCase):
    def test_estimate_messages_tokens_skips_base64_and_charges_1200_per_image(self) -> None:
        huge_b64 = "A" * 800_000
        msgs_openai = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "看图"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "附件图"},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{huge_b64}", "detail": "high"}},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{huge_b64}", "detail": "high"}},
                ],
            },
        ]
        tok_openai = asst._estimate_messages_tokens(msgs_openai)
        self.assertGreaterEqual(tok_openai, 2 * asst.IMAGE_TOKEN_COST)
        self.assertLess(tok_openai, 3000)

        msgs_anthropic = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": [
                            {"type": "text", "text": "ok"},
                            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": huge_b64}},
                        ],
                    }
                ],
            }
        ]
        tok_anth = asst._estimate_messages_tokens(msgs_anthropic)
        self.assertGreaterEqual(tok_anth, asst.IMAGE_TOKEN_COST)
        self.assertLess(tok_anth, 2000)

    def test_evidence_pool_snapshot_hydration_and_visual_assets_read(self) -> None:
        p1 = tools.EvidencePool()
        c1, _ = p1.add_read_result(
            vault_id="v1",
            vault_name="主库",
            source="doc1.md",
            line_start=1,
            line_end=20,
            page_num=None,
            text="first chunk",
            visual_assets=["fig1.png"],
        )
        c2, _ = p1.add_read_result(
            vault_id="v1",
            vault_name="主库",
            source="doc2.pdf",
            line_start=None,
            line_end=None,
            page_num=0,
            text="pdf page 1",
            visual_assets=["page-001.png"],
        )
        self.assertEqual(c1["n"], 1)
        self.assertEqual(c2["n"], 2)
        self.assertEqual(c1["visual_assets"], ["fig1.png"])

        snap = p1.to_snapshot()
        p2 = tools.EvidencePool.from_snapshot(snap)
        c3, merged3 = p2.add_read_result(
            vault_id="v1",
            vault_name="主库",
            source="doc3.md",
            line_start=1,
            line_end=15,
            page_num=None,
            text="third chunk",
            visual_assets=["fig3.png"],
        )
        self.assertFalse(merged3)
        self.assertEqual(c3["n"], 3)

        # Verify _StreamingCiteFilter preserves prior [1], [2] and new [3], while stripping [4].
        emitted: list[str] = []
        valid_set = {int(c["n"]) for c in p2.snapshot()[0]}
        cf = asst._StreamingCiteFilter(lambda: valid_set, lambda k, v: emitted.append(str(v)) if k == "delta" else None)
        cf.feed("结论见[1][3]，幻觉[4]。")
        cf.flush()
        self.assertEqual("".join(emitted), "结论见[1][3]，幻觉。")


class TestVisualResizingBypassAndSecurityGuard(unittest.TestCase):
    def test_sensitive_vault_blocks_remote_vlm_with_403_and_allows_loopback(self) -> None:
        pool = tools.EvidencePool()
        called = False

        def _vis_fn(_vid: str, _src: str, _ast: str | None, _pn: int | None):
            nonlocal called
            called = True
            return {"image_bytes": _make_tiny_png(), "mime": "image/png"}

        # Sensitive + remote VLM endpoint -> 403 blocked
        ex_block = tools.AgentToolExecutor(
            pool=pool,
            vault_meta={"v_sens": {"id": "v_sens", "name": "机密库", "kind": "local", "sensitive": True}},
            session_is_sensitive=True,
            supports_vision=True,
            effective_vlm_base_url="https://api.openai.com/v1",
            local_visual_fn=_vis_fn,
        )
        res_block = ex_block.execute("kb_inspect_visual", {"vault": "v_sens", "source": "a.png"}, asst.CancelToken())
        self.assertFalse(called)
        self.assertEqual(res_block.get("code"), 403)
        self.assertIn("403", res_block["tool_text"])

        # Remote vault -> 403 blocked
        ex_rem = tools.AgentToolExecutor(
            pool=pool,
            vault_meta={"v_rem": {"id": "v_rem", "name": "远端库", "kind": "remote", "sensitive": False}},
            supports_vision=True,
            effective_vlm_base_url="https://api.openai.com/v1",
            local_visual_fn=_vis_fn,
        )
        res_rem = ex_rem.execute("kb_inspect_visual", {"vault": "v_rem", "source": "a.png"}, asst.CancelToken())
        self.assertFalse(called)
        self.assertEqual(res_rem.get("code"), 403)

        # Sensitive + loopback VLM endpoint -> allowed
        ex_ok = tools.AgentToolExecutor(
            pool=pool,
            vault_meta={"v_sens": {"id": "v_sens", "name": "机密库", "kind": "local", "sensitive": True}},
            session_is_sensitive=True,
            supports_vision=True,
            effective_vlm_base_url="http://127.0.0.1:8080/v1",
            local_visual_fn=_vis_fn,
        )
        res_ok = ex_ok.execute("kb_inspect_visual", {"vault": "v_sens", "source": "a.png"}, asst.CancelToken())
        self.assertTrue(called)
        self.assertIsNone(res_ok.get("error"))
        self.assertEqual(len(res_ok.get("images") or []), 1)

    def test_vlm_bypass_when_supports_vision_false(self) -> None:
        pool = tools.EvidencePool()
        captured_timeout: list[int] = []

        class _FakeVLM:
            base_url = "http://127.0.0.1:9000/v1"
            timeout_sec = 90

            def caption_image(self, path: Path) -> str:
                captured_timeout.append(self.timeout_sec)
                self.assert_path = path
                return "```mermaid\ngraph LR\nA-->B\n```\n节点A连接到节点B"

        ex = tools.AgentToolExecutor(
            pool=pool,
            vault_meta={"v1": {"id": "v1", "name": "主库", "kind": "local"}},
            supports_vision=False,
            vlm_ready=True,
            vlm_provider=_FakeVLM(),
            local_visual_fn=lambda vid, src, ast, pn: [
                {"type": "text", "text": json.dumps({"asset": "arch.png", "page_num": 0})},
                {"type": "image", "data": base64.b64encode(_make_tiny_png()).decode("ascii"), "mimeType": "image/png"},
            ],
        )
        res = ex.execute(
            "kb_inspect_visual",
            {"vault": "v1", "source": "docs/spec.pdf", "page_num": 0},
            asst.CancelToken(),
        )
        self.assertEqual(captured_timeout, [30])
        self.assertEqual(res["images"], [])
        self.assertIn("mermaid", res["tool_text"])
        self.assertEqual(len(pool.snapshot()[0]), 1)
        self.assertEqual(pool.snapshot()[0][0]["visual_assets"], ["arch.png"])

    def test_resize_degradation_without_sips_and_pdftoppm_scale_to_1280(self) -> None:
        # 1) PDF scale-to 1280
        with mock.patch.object(tools, "resolve_external_tool", return_value="/usr/local/bin/pdftoppm"), mock.patch.object(
            tools.subprocess, "run"
        ) as m_run:
            def _fake_pdf(cmd, **_kw):
                out_png = Path(f"{cmd[-1]}.png")
                out_png.write_bytes(_make_tiny_png(1280, 960))
                return mock.Mock(returncode=0)

            m_run.side_effect = _fake_pdf
            img_b, err = tools.render_pdf_page_scaled(Path("/tmp/demo.pdf"), 2, scale_to=1280)
            self.assertEqual(err, "")
            self.assertIsNotNone(img_b)
            cmd_used = m_run.call_args[0][0]
            self.assertIn("-scale-to", cmd_used)
            self.assertIn("1280", cmd_used)
            # 0-based page 2 -> 1-based -f 3 -l 3
            self.assertEqual(cmd_used[cmd_used.index("-f") + 1], "3")

        # 2) macOS sips -Z 1280 invoked for large dimension PNG
        with mock.patch.object(tools.sys, "platform", "darwin"), mock.patch.object(
            tools, "_SIPS_BIN", "/usr/bin/sips"
        ), mock.patch.object(tools.Path, "is_file", return_value=True), mock.patch.object(
            tools.subprocess, "run"
        ) as m_sips:
            def _fake_sips(cmd, **_kw):
                Path(cmd[-1]).write_bytes(_make_tiny_png(1280, 720))
                return mock.Mock(returncode=0)

            m_sips.side_effect = _fake_sips
            prep = tools.prepare_visual_image_bytes(_make_tiny_png(2560, 1440), "image/png")
            self.assertTrue(prep["ok"])
            self.assertTrue(prep["resized"])
            sips_cmd = m_sips.call_args[0][0]
            self.assertEqual(sips_cmd[:3], ["/usr/bin/sips", "-Z", "1280"])

        # 3) Without resize tool: > 4 MiB fails, > 512 KB attaches hint or uses VLM bypass
        with mock.patch.object(tools.sys, "platform", "linux"):
            over_4m = b"\x00" * (4 * 1024 * 1024 + 10)
            prep_fail = tools.prepare_visual_image_bytes(over_4m, "image/png")
            self.assertFalse(prep_fail["ok"])

            mid_600k = _make_tiny_png(800, 600) + (b"\x00" * 600_000)
            prep_mid = tools.prepare_visual_image_bytes(mid_600k, "image/png")
            self.assertTrue(prep_mid["ok"])
            self.assertTrue(prep_mid["resize_tool_missing"])
            self.assertTrue(prep_mid["exceeds_soft_threshold"])


class TestDualProtocolInjectionAndTwoPhaseIsolation(unittest.TestCase):
    def test_openai_and_anthropic_image_injection_folding_and_agent_forced(self) -> None:
        tiny_b64 = base64.b64encode(_make_tiny_png()).decode("ascii")
        big_b64 = base64.b64encode(_make_tiny_png(1024, 768) + b"x" * 200_000).decode("ascii")

        for proto in ("openai", "anthropic"):
            pool = tools.EvidencePool()
            ex = tools.AgentToolExecutor(
                pool=pool,
                vault_meta={"v1": {"id": "v1", "name": "主库", "kind": "local"}},
                supports_vision=True,
                local_visual_fn=lambda vid, src, ast, pn: {
                    "data": big_b64,
                    "mime": "image/png",
                    "asset": ast or "fig.png",
                },
            )

            recorded_payloads: list[list[dict]] = []
            forced_payloads: list[list[dict]] = []
            round_n = 0

            def _fake_step(**kwargs):
                nonlocal round_n
                round_n += 1
                recorded_payloads.append(kwargs["messages"])
                if round_n == 1:
                    return {
                        "channel": "plain",
                        "content": "",
                        "reasoning_content": "",
                        "saw_thinking": False,
                        "tool_calls": [
                            {"id": "c1", "name": "kb_inspect_visual", "arguments": {"vault": "v1", "source": "a.md", "asset": "r1.png"}}
                        ],
                        "raw_tool_calls": [
                            {"id": "c1", "type": "function", "function": {"name": "kb_inspect_visual", "arguments": '{"vault":"v1","source":"a.md","asset":"r1.png"}'}}
                        ],
                        "raw_content_blocks": [
                            {"type": "tool_use", "id": "c1", "name": "kb_inspect_visual", "input": {"vault": "v1", "source": "a.md", "asset": "r1.png"}}
                        ],
                        "truncated": False,
                        "truncated_tool_calls": False,
                        "finish_reason": "tool_calls",
                        "streamed_delta": False,
                    }
                # Round 2 calls 3 visual tools (4th visual skipped by max_visual_calls=3 in next test; here 3 total in r2)
                return {
                    "channel": "plain",
                    "content": "",
                    "reasoning_content": "",
                    "saw_thinking": False,
                    "tool_calls": [
                        {"id": "c2", "name": "kb_inspect_visual", "arguments": {"vault": "v1", "source": "b.md", "asset": "r2_1.png"}},
                        {"id": "c3", "name": "kb_inspect_visual", "arguments": {"vault": "v1", "source": "b.md", "asset": "r2_2.png"}},
                        {"id": "c4", "name": "kb_inspect_visual", "arguments": {"vault": "v1", "source": "b.md", "asset": "r2_3.png"}},
                    ],
                    "raw_tool_calls": [
                        {"id": f"c{i}", "type": "function", "function": {"name": "kb_inspect_visual", "arguments": json.dumps({"vault": "v1", "source": "b.md", "asset": f"r2_{i-1}.png"})}}
                        for i in (2, 3, 4)
                    ],
                    "raw_content_blocks": [
                        {"type": "tool_use", "id": f"c{i}", "name": "kb_inspect_visual", "input": {"vault": "v1", "source": "b.md", "asset": f"r2_{i-1}.png"}}
                        for i in (2, 3, 4)
                    ],
                    "truncated": False,
                    "truncated_tool_calls": False,
                    "finish_reason": "tool_calls",
                    "streamed_delta": False,
                }

            def _fake_forced(**kwargs):
                forced_payloads.append(kwargs["messages"])
                kwargs["emit"]("delta", "根据[1]得出结论。")
                return "plain", False

            step_patch = mock.patch.object(
                asst,
                "_call_anthropic_tool_step" if proto == "anthropic" else "_call_openai_tool_step",
                side_effect=_fake_step,
            )
            forced_patch = mock.patch.object(
                asst,
                "_call_anthropic" if proto == "anthropic" else "_call_openai_compat",
                side_effect=_fake_forced,
            )
            with step_patch, forced_patch, mock.patch.object(tools, "prepare_visual_image_bytes", return_value={
                "ok": True, "bytes": base64.b64decode(tiny_b64), "mime": "image/png",
                "resized": False, "resize_tool_missing": False, "exceeds_soft_threshold": False, "error": "",
            }):
                events = list(
                    asst.agent_answer(
                        question="请看图分析架构图",
                        vault_catalog=_sample_catalog(),
                        execute_tool=ex.execute,
                        prepare_tool=ex.prepare_call,
                        commit_tool=ex.commit_call,
                        fallback_retrieve_all=ex.fallback_retrieve_all,
                        get_evidence_snapshot=pool.snapshot,
                        llm_runtime={
                            "protocol": proto,
                            "base_url": "http://127.0.0.1:8080/v1",
                            "model": "vlm-test",
                            "supports_vision": True,
                        },
                        max_rounds=2,
                        max_visual_calls=4,
                    )
                )

            done_ev = [v for k, v in events if k == "done"][0]
            self.assertEqual(done_ev["retrieval_mode"], "agent_forced")

            # Verify Round 2 prompt received Round 1 image in exact protocol format
            r2_msgs = recorded_payloads[1]
            if proto == "openai":
                tool_msgs = [m for m in r2_msgs if m.get("role") == "tool"]
                self.assertEqual(len(tool_msgs), 1)
                self.assertIsInstance(tool_msgs[0]["content"], str)
                self.assertEqual(r2_msgs[-1]["role"], "user")
                img_blocks = [b for b in r2_msgs[-1]["content"] if isinstance(b, dict) and b.get("type") == "image_url"]
                self.assertEqual(len(img_blocks), 1)
                self.assertEqual(img_blocks[0]["image_url"]["detail"], "high")
            else:
                tool_res_msg = r2_msgs[-1]
                self.assertEqual(tool_res_msg["role"], "user")
                tr = tool_res_msg["content"][0]
                self.assertEqual(tr["type"], "tool_result")
                self.assertTrue(any(b.get("type") == "image" for b in tr["content"]))

            # Verify agent_forced kept <= 2 active images even though Round 2 produced 3 images!
            f_msgs = forced_payloads[0]
            last_content = f_msgs[-1]["content"]
            self.assertIsInstance(last_content, list)
            img_type = "image" if proto == "anthropic" else "image_url"
            active_forced_imgs = [b for b in last_content if isinstance(b, dict) and b.get("type") == img_type]
            self.assertEqual(len(active_forced_imgs), 2)
            # And the dropped 3rd image was folded into text summary
            self.assertIn("[图像已折叠: b.md/r2_1.png]", last_content[0]["text"])

    def test_two_phase_write_isolation_and_workbench_forced_artifact(self) -> None:
        pool = tools.EvidencePool()
        main_tid = threading.get_ident()
        write_thread_ids: list[int] = []
        inspect_auth_check: list[dict] = []

        def _local_ctx(vid, q, ft, mt):
            return {"wiki_hits": [], "primary_hits": [{"source": "spec.md", "line_start": 1, "line_end": 10, "content": "数据 42"}], "memory_hits": []}

        def _doc_draft(args):
            write_thread_ids.append(threading.get_ident())
            return {
                "artifact": {"kind": "doc_draft", "title": args["title"], "content": args["content"], "rev": 1},
                "tool_text": "草稿已生成 rev=1",
            }

        def _office_inspect(args):
            inspect_auth_check.append(args)
            return {"format": "xlsx", "sheets": ["Sheet1"]}

        ex = tools.AgentToolExecutor(
            pool=pool,
            vault_meta={"v1": {"id": "v1", "name": "主库", "kind": "local"}},
            local_context_fn=_local_ctx,
            office_inspect_fn=_office_inspect,
            doc_draft_fn=_doc_draft,
        )

        # Verify office_inspect / office_build reading vault source without authorized vault is rejected!
        bad_ins = ex.execute("office_inspect", {"source": "budget.xlsx"}, asst.CancelToken())
        self.assertTrue(bad_ins.get("error"))
        bad_bld = ex.execute("office_build", {"format": "docx", "title": "t", "source": "tpl.docx"}, asst.CancelToken())
        self.assertTrue(bad_bld.get("error"))

        # Verify office_inspect with authorized vault succeeds
        ok_ins = ex.execute("office_inspect", {"vault": "v1", "source": "budget.xlsx"}, asst.CancelToken())
        self.assertIsNone(ok_ins.get("error"))
        self.assertEqual(len(inspect_auth_check), 1)

        # Verify parallel round with kb_context + doc_draft executes doc_draft ONLY on commit thread (same as worker thread, NOT ThreadPoolExecutor)!
        # Run prepare_call in ThreadPoolExecutor directly to prove write handler is NOT invoked in Phase 1:
        with asst.ThreadPoolExecutor(max_workers=2) as tp:
            p_read = tp.submit(ex.prepare_call, "kb_context", {"vault": "v1", "question": "q"}, asst.CancelToken()).result()
            p_write = tp.submit(ex.prepare_call, "doc_draft", {"title": "报告", "content": "正文[1]"}, asst.CancelToken()).result()
        self.assertEqual(write_thread_ids, [])  # NEVER ran during Phase 1!
        ex.commit_call(p_read)
        ex.commit_call(p_write)
        self.assertEqual(write_thread_ids, [main_tid])  # Ran strictly on main thread in Phase 2!

        # Verify workbench step_max_tokens = min(cfg_max_tokens, 12288)
        self.assertEqual(asst._agent_initial_max_tokens({"max_tokens": 16384}, workbench_active=True), 12288)
        self.assertEqual(asst._agent_initial_max_tokens({"max_tokens": 8192}, workbench_active=True), 8192)

        # Verify workbench agent_forced without any artifact emits SSE ("artifact", ...) without discarding workbench
        pool2 = tools.EvidencePool()
        ex2 = tools.AgentToolExecutor(
            pool=pool2,
            vault_meta={"v1": {"id": "v1", "name": "主库", "kind": "local"}},
            local_context_fn=_local_ctx,
        )

        def _step_only_ctx(**_kw):
            return {
                "channel": "plain",
                "content": "",
                "reasoning_content": "",
                "saw_thinking": False,
                "tool_calls": [{"id": "tc1", "name": "kb_context", "arguments": {"vault": "v1", "question": "参数"}}],
                "raw_tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "kb_context", "arguments": '{"vault":"v1","question":"参数"}'}}],
                "raw_content_blocks": [],
                "truncated": False,
                "truncated_tool_calls": False,
                "finish_reason": "tool_calls",
                "streamed_delta": False,
            }

        def _forced_draft(**kwargs):
            kwargs["emit"]("delta", "# 巡检结论\n核心数值为 42[1]。")
            return "plain", False

        with mock.patch.object(asst, "_call_openai_tool_step", side_effect=_step_only_ctx), mock.patch.object(
            asst, "_call_openai_compat", side_effect=_forced_draft
        ):
            evs = list(
                asst.agent_answer(
                    question="请起草工作台报告",
                    vault_catalog=_sample_catalog(),
                    execute_tool=ex2.execute,
                    prepare_tool=ex2.prepare_call,
                    commit_tool=ex2.commit_call,
                    fallback_retrieve_all=ex2.fallback_retrieve_all,
                    get_evidence_snapshot=pool2.snapshot,
                    llm_runtime={"protocol": "openai", "base_url": "http://127.0.0.1:8080/v1", "model": "m"},
                    max_rounds=1,
                    workbench_active=True,
                )
            )
        art_evs = [v for k, v in evs if k == "artifact"]
        done_ev = [v for k, v in evs if k == "done"][0]
        self.assertEqual(len(art_evs), 1)
        self.assertEqual(art_evs[0]["kind"], "doc_draft")
        self.assertTrue(done_ev["workbench_preserved"])
        self.assertTrue(len(art_evs[0]["blocks"]) >= 2)


        # Verify parallel round inside agent_answer with [kb_context, doc_draft] runs kb_context in pool and doc_draft serially on commit thread
        agent_write_threads: list[int] = []
        agent_read_threads: list[int] = []
        worker_main_threads: list[int] = []

        def _ctx_threaded(vid, q, ft, mt):
            agent_read_threads.append(threading.get_ident())
            return {"wiki_hits": [], "primary_hits": [{"source": "spec.md", "line_start": 1, "line_end": 5, "content": "ok"}], "memory_hits": []}

        def _draft_serial(args):
            agent_write_threads.append(threading.get_ident())
            return {"artifact": {"kind": "doc_draft", "title": args["title"], "content": args["content"], "rev": 1}, "tool_text": "ok"}

        pool_par = tools.EvidencePool()
        ex_par = tools.AgentToolExecutor(
            pool=pool_par,
            vault_meta={"v1": {"id": "v1", "name": "主库", "kind": "local"}},
            local_context_fn=_ctx_threaded,
            doc_draft_fn=_draft_serial,
        )
        orig_commit = ex_par.commit_call

        def _spy_commit(pkt):
            worker_main_threads.append(threading.get_ident())
            return orig_commit(pkt)

        r_idx = 0

        def _step_par(**_kw):
            nonlocal r_idx
            r_idx += 1
            if r_idx == 1:
                return {
                    "channel": "plain",
                    "content": "",
                    "reasoning_content": "",
                    "saw_thinking": False,
                    "tool_calls": [
                        {"id": "tc1", "name": "kb_context", "arguments": {"vault": "v1", "question": "q"}},
                        {"id": "tc2", "name": "doc_draft", "arguments": {"title": "T", "content": "C[1]"}},
                    ],
                    "raw_tool_calls": [
                        {"id": "tc1", "type": "function", "function": {"name": "kb_context", "arguments": '{"vault":"v1","question":"q"}'}},
                        {"id": "tc2", "type": "function", "function": {"name": "doc_draft", "arguments": '{"title":"T","content":"C[1]"}'}},
                    ],
                    "raw_content_blocks": [],
                    "truncated": False,
                    "truncated_tool_calls": False,
                    "finish_reason": "tool_calls",
                    "streamed_delta": False,
                }
            return {
                "channel": "plain",
                "content": "完成[1]。",
                "reasoning_content": "",
                "saw_thinking": False,
                "tool_calls": [],
                "raw_tool_calls": [],
                "raw_content_blocks": [],
                "truncated": False,
                "truncated_tool_calls": False,
                "finish_reason": "stop",
                "streamed_delta": False,
            }

        with mock.patch.object(asst, "_call_openai_tool_step", side_effect=_step_par):
            evs_par = list(
                asst.agent_answer(
                    question="请检索并起草文档",
                    vault_catalog=_sample_catalog(),
                    execute_tool=ex_par.execute,
                    prepare_tool=ex_par.prepare_call,
                    commit_tool=_spy_commit,
                    fallback_retrieve_all=ex_par.fallback_retrieve_all,
                    get_evidence_snapshot=pool_par.snapshot,
                    llm_runtime={"protocol": "openai", "base_url": "http://127.0.0.1:8080/v1", "model": "m"},
                    workbench_active=True,
                )
            )
        self.assertEqual(len(agent_read_threads), 1)
        self.assertEqual(len(agent_write_threads), 1)
        self.assertEqual(agent_write_threads[0], worker_main_threads[0])
        self.assertNotEqual(agent_read_threads[0], worker_main_threads[0])
        self.assertTrue(any(k == "artifact" for k, _ in evs_par))

    def test_max_visual_calls_cap_and_workbench_dual_budgets(self) -> None:
        tiny_b64 = base64.b64encode(_make_tiny_png()).decode("ascii")
        pool = tools.EvidencePool()
        ex = tools.AgentToolExecutor(
            pool=pool,
            vault_meta={"v1": {"id": "v1", "name": "主库", "kind": "local"}},
            supports_vision=True,
            local_context_fn=lambda vid, q, ft, mt: {"wiki_hits": [], "primary_hits": [{"source": "d.md", "line_start": 1, "line_end": 5, "content": "x"}], "memory_hits": []},
            local_visual_fn=lambda vid, src, ast, pn: {"data": tiny_b64, "mime": "image/png", "asset": ast or "a.png"},
            doc_draft_fn=lambda args: {"artifact": {"kind": "doc_draft", "title": args["title"], "content": args["content"]}, "tool_text": "ok"},
        )

        # 4 visual calls in 1 round -> 4th is skipped with visual_budget_limit
        def _step_vis(**_kw):
            return {
                "channel": "plain",
                "content": "",
                "reasoning_content": "",
                "saw_thinking": False,
                "tool_calls": [
                    {"id": f"v{i}", "name": "kb_inspect_visual", "arguments": {"vault": "v1", "source": "a.md", "asset": f"p{i}.png"}}
                    for i in range(1, 5)
                ],
                "raw_tool_calls": [
                    {"id": f"v{i}", "type": "function", "function": {"name": "kb_inspect_visual", "arguments": json.dumps({"vault": "v1", "source": "a.md", "asset": f"p{i}.png"})}}
                    for i in range(1, 5)
                ],
                "raw_content_blocks": [],
                "truncated": False,
                "truncated_tool_calls": False,
                "finish_reason": "tool_calls",
                "streamed_delta": False,
            }

        with mock.patch.object(asst, "_call_openai_tool_step", side_effect=_step_vis), mock.patch.object(
            asst, "_call_openai_compat", side_effect=lambda **kw: (kw["emit"]("delta", "结论[1]。"), ("plain", False))[1]
        ), mock.patch.object(tools, "prepare_visual_image_bytes", return_value={
            "ok": True, "bytes": base64.b64decode(tiny_b64), "mime": "image/png",
            "resized": False, "resize_tool_missing": False, "exceeds_soft_threshold": False, "error": "",
        }):
            evs = list(
                asst.agent_answer(
                    question="请看图分析",
                    vault_catalog=_sample_catalog(),
                    execute_tool=ex.execute,
                    prepare_tool=ex.prepare_call,
                    commit_tool=ex.commit_call,
                    fallback_retrieve_all=ex.fallback_retrieve_all,
                    get_evidence_snapshot=pool.snapshot,
                    llm_runtime={"protocol": "openai", "base_url": "http://127.0.0.1:8080/v1", "model": "m", "supports_vision": True},
                    max_rounds=1,
                    max_visual_calls=3,
                )
            )
        skipped_vis = [v for k, v in evs if k == "tool" and v.get("status") == "skipped"]
        self.assertEqual(len(skipped_vis), 1)
        self.assertEqual(skipped_vis[0]["reason"], "visual_budget_limit")

        # Workbench dual budget: 8 retrieval calls + 2 artifact ops in same session -> both succeed!
        wb_round = 0

        def _step_wb(**_kw):
            nonlocal wb_round
            wb_round += 1
            if wb_round == 1:
                tcs = [
                    {"id": f"r{i}", "name": "kb_context", "arguments": {"vault": "v1", "question": f"q{i}"}}
                    for i in range(1, 9)
                ] + [
                    {"id": "w1", "name": "doc_draft", "arguments": {"title": "A", "content": "B[1]"}},
                    {"id": "w2", "name": "doc_draft", "arguments": {"title": "A2", "content": "B2[1]"}},
                ]
                return {
                    "channel": "plain",
                    "content": "",
                    "reasoning_content": "",
                    "saw_thinking": False,
                    "tool_calls": tcs,
                    "raw_tool_calls": [
                        {"id": t["id"], "type": "function", "function": {"name": t["name"], "arguments": json.dumps(t["arguments"])}}
                        for t in tcs
                    ],
                    "raw_content_blocks": [],
                    "truncated": False,
                    "truncated_tool_calls": False,
                    "finish_reason": "tool_calls",
                    "streamed_delta": False,
                }
            return {
                "channel": "plain",
                "content": "完成[1]。",
                "reasoning_content": "",
                "saw_thinking": False,
                "tool_calls": [],
                "raw_tool_calls": [],
                "raw_content_blocks": [],
                "truncated": False,
                "truncated_tool_calls": False,
                "finish_reason": "stop",
                "streamed_delta": False,
            }

        with mock.patch.object(asst, "_call_openai_tool_step", side_effect=_step_wb):
            evs_wb = list(
                asst.agent_answer(
                    question="请起草文档",
                    vault_catalog=_sample_catalog(),
                    execute_tool=ex.execute,
                    prepare_tool=ex.prepare_call,
                    commit_tool=ex.commit_call,
                    fallback_retrieve_all=ex.fallback_retrieve_all,
                    get_evidence_snapshot=pool.snapshot,
                    llm_runtime={"protocol": "openai", "base_url": "http://127.0.0.1:8080/v1", "model": "m"},
                    workbench_active=True,
                )
            )
        done_wb = [v for k, v in evs_wb if k == "done"][0]
        self.assertEqual(done_wb["tool_calls"], 10)
        self.assertEqual([v for k, v in evs_wb if k == "tool" and v.get("status") == "skipped"], [])


class TestDeepResearchVisualCandidates(unittest.TestCase):
    def test_deep_research_done_includes_visual_candidates(self) -> None:
        pool = tools.EvidencePool()
        ex = tools.AgentToolExecutor(
            pool=pool,
            vault_meta={"v1": {"id": "v1", "name": "主库", "kind": "local"}},
            local_context_fn=lambda vid, q, ft, mt: {
                "wiki_hits": [],
                "primary_hits": [
                    {
                        "source": "arch.pdf",
                        "page_num": 0,
                        "heading": "系统架构",
                        "content": "架构见附图",
                        "visual_assets": ["page-001.png", "fig-arch.png"],
                    }
                ],
                "memory_hits": [],
            },
        )
        plan = {
            "title": "架构研究",
            "outline": ["一、总览"],
            "sub_questions": [{"query": "系统架构", "focus_terms": ["架构"]}],
        }
        with mock.patch.object(asst, "_call_openai_compat", side_effect=lambda **kw: (kw["emit"]("delta", "# 报告\n内容[1]。"), ("plain", False))[1]):
            evs = list(
                asst.deep_research_answer(
                    question="研究系统架构",
                    vault_catalog=_sample_catalog(),
                    execute_tool=ex.execute,
                    prepare_tool=ex.prepare_call,
                    commit_tool=ex.commit_call,
                    fallback_retrieve_all=ex.fallback_retrieve_all,
                    get_evidence_snapshot=pool.snapshot,
                    research_plan=plan,
                    llm_runtime={"protocol": "openai", "base_url": "http://127.0.0.1:8080/v1", "model": "m"},
                )
            )
        done_ev = [v for k, v in evs if k == "done"][0]
        vcands = done_ev.get("visual_candidates")
        self.assertIsInstance(vcands, list)
        self.assertEqual([c["asset"] for c in vcands], ["page-001.png", "fig-arch.png"])
        self.assertEqual(vcands[0]["source"], "arch.pdf")
        self.assertEqual(vcands[0]["page_num"], 0)

    def test_studio_layout_prompt_prefix_cache_invariance_and_template_path_ban(self) -> None:
        base_prompt = asst.build_agent_system_prompt(
            _sample_catalog(),
            active_tools=asst.AGENT_TOOL_SCHEMAS,
        )
        self.assertNotIn("办公排版与汇报结构规范", base_prompt)
        self.assertNotIn("工作台工具补充", base_prompt)

        studio_prompt = asst.build_agent_system_prompt(
            _sample_catalog(),
            active_tools=list(asst.AGENT_TOOL_SCHEMAS) + list(asst.AGENT_STUDIO_TOOL_SCHEMAS),
        )
        self.assertIn("办公排版与汇报结构规范", studio_prompt)
        self.assertIn("工作台工具补充", studio_prompt)

        # Verify raw template_path is strictly forbidden in office_build
        pool = tools.EvidencePool()
        ex = tools.AgentToolExecutor(
            pool=pool,
            vault_meta={"v1": {"id": "v1", "name": "主库", "kind": "local"}},
            local_context_fn=lambda vid, q, ft, mt: {"wiki_hits": [], "primary_hits": [], "memory_hits": []},
        )
        bad_tpl = ex.execute(
            "office_build",
            {"format": "pptx", "title": "母版测试", "template_path": "/etc/passwd"},
            asst.CancelToken(),
        )
        self.assertTrue(bad_tpl.get("error"))
        self.assertIn("template_path", bad_tpl["error"])

        bad_aid = ex.execute(
            "office_build",
            {"format": "pptx", "title": "母版测试", "template_artifact_id": "../escape"},
            asst.CancelToken(),
        )
        self.assertTrue(bad_aid.get("error"))

    def test_tool_read_search_and_pool_preserve_12_visual_assets(self) -> None:
        import tempfile
        import zipfile
        from wiki_context.config import VaultConfig
        from wiki_context.conversation_store import _strip_citation_for_storage
        from wiki_context.mcp_server import KBService
        from wiki_context.scaffold import init_vault
        from wiki_context.sync import sync_vault

        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "vault"
            init_vault(v, name="VisualReadSearch")
            cfg = VaultConfig.load(v)
            docx_p = cfg.sources_root / "4c_visual.docx"
            img_blob = _make_tiny_png(64, 64) + (b"\x00" * 5000)
            doc_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:body><w:p><w:r><w:t>4C部件反光贴缺失检测规范</w:t></w:r></w:p></w:body></w:document>'
            )
            ct_xml = '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>'
            with zipfile.ZipFile(docx_p, "w") as zf:
                zf.writestr("[Content_Types].xml", ct_xml)
                zf.writestr("word/document.xml", doc_xml)
                for idx in range(1, 15):
                    zf.writestr(f"word/media/image{idx}.png", img_blob)

            sync_vault(v, rebuild=True)
            svc = KBService(v)
            try:
                rd = svc.tool_read({"source": "史料/4c_visual.docx", "start": 1, "end": 50})
                self.assertIn("visual_assets", rd)
                self.assertEqual(len(rd["visual_assets"]), 12)
                self.assertTrue(rd["visual_assets"][0].endswith("image1.png"))

                sr = svc.tool_search({"query": "反光贴缺失", "k": 5})
                self.assertTrue(sr["hits"])
                self.assertIn("visual_assets", sr["hits"][0])
                self.assertEqual(len(sr["hits"][0]["visual_assets"]), 6)

                pool = tools.EvidencePool()
                cit, _ = pool.add_read_result(
                    vault_id="v1",
                    vault_name="主库",
                    source="史料/4c_visual.docx",
                    line_start=1,
                    line_end=10,
                    page_num=None,
                    text=rd["text"],
                    visual_assets=rd["visual_assets"],
                )
                self.assertEqual(len(cit["visual_assets"]), 12)
                stored = _strip_citation_for_storage(cit)
                self.assertEqual(len(stored["visual_assets"]), 12)
            finally:
                svc.close()

    def test_tool_read_prioritizes_anchored_visual_assets(self) -> None:
        import tempfile
        from wiki_context.mcp_server import KBService
        from wiki_context.scaffold import init_vault
        from wiki_context.sync import sync_vault

        with tempfile.TemporaryDirectory() as tmp:
            v = Path(tmp) / "vault"
            init_vault(v, layout="zh")
            asset_dir = v / "史料_md" / ".assets" / "spec.md"
            asset_dir.mkdir(parents=True, exist_ok=True)
            img_blob = _make_tiny_png(32, 32)
            asset_entries = []
            for idx in range(1, 61):
                fname = f"image{idx}.png"
                if idx <= 48:
                    (asset_dir / fname).write_bytes(img_blob)
                asset_entries.append(
                    {
                        "asset_id": fname,
                        "name": fname,
                        "mime": "image/png",
                        "extracted": idx <= 48,
                        "archive_member": f"word/media/{fname}",
                    }
                )
            lines = [f"第 {i} 行说明文本" for i in range(1, 22)]
            lines.append("#### C_ZTDX 整体吊弦")
            lines.append("[附图: image55.png, image56.png]")
            lines.extend(f"第 {i} 行补充说明" for i in range(24, 31))
            (v / "史料" / "spec.md").write_text("\n".join(lines), encoding="utf-8")
            sync_vault(v, force=True, config_dir=None, rebuild=False)
            sidecar_p = v / "史料_md" / "spec.md.json"
            sc = json.loads(sidecar_p.read_text(encoding="utf-8"))
            sc["assets"] = asset_entries
            sidecar_p.write_text(json.dumps(sc, ensure_ascii=False), encoding="utf-8")
            sync_vault(v, force=False, config_dir=None, rebuild=True)

            svc = KBService(v)
            try:
                res = svc.tool_read({"source": "史料/spec.md", "mode": "lines", "start_line": 20, "end_line": 36})
                self.assertIn("[附图: image55.png, image56.png]", res.get("text") or "")
                v_assets = res.get("visual_assets") or []
                self.assertGreaterEqual(len(v_assets), 2, res)
                self.assertEqual(v_assets[:2], ["image55.png", "image56.png"])
            finally:
                svc.close()

    def test_evidence_pool_merge_preserves_up_to_24_visual_assets(self) -> None:
        from wiki_context.conversation_store import _strip_citation_for_storage

        pool = tools.EvidencePool()
        c1, m1 = pool.add_read_result(
            vault_id="v1",
            vault_name="主库",
            source="史料/4C.docx",
            line_start=18,
            line_end=50,
            page_num=None,
            text="first slice",
            visual_assets=[f"image{i}.png" for i in range(1, 13)],
        )
        self.assertFalse(m1)
        self.assertEqual(len(c1["visual_assets"]), 12)
        c2, m2 = pool.add_read_result(
            vault_id="v1",
            vault_name="主库",
            source="史料/4C.docx",
            line_start=51,
            line_end=90,
            page_num=None,
            text="second slice",
            visual_assets=["image17.png", "image18.png", "image19.png", "image20.png"],
        )
        self.assertTrue(m2)
        self.assertEqual(len(c2["visual_assets"]), 16)
        self.assertIn("image17.png", c2["visual_assets"])
        stored = _strip_citation_for_storage(c2)
        self.assertEqual(len(stored["visual_assets"]), 16)
        self.assertIn("image20.png", stored["visual_assets"])


if __name__ == "__main__":
    unittest.main()
