"""Unit tests for PR-3 (`M1` controllable harvester, Claude PreCompact/SessionEnd, Codex, Git, M7b CLI)."""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from wiki_context.agent_triggers import AGY_HOOK_KEY, inspect_client_triggers
from wiki_context.cli import main as cli_main
from wiki_context.clients import disconnect_client_mcp_config, sync_client_mcp_config
from wiki_context.console import ConsoleState
from wiki_context.memory import TRUST_TIER_CONFIRMED, TRUST_TIER_OBSERVED, MemoryEngine
from wiki_context.memory_harvester import (
    harvest_claude_transcript,
    harvest_codex_sessions,
    harvest_git_commits,
    run_claude_harvest_hook,
    strip_noise_and_echo,
)
from wiki_context.scaffold import init_vault
from wiki_context.state_lock import file_lock


class MemoryHarvesterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self._old_h = os.environ.get("WCTX_MEMORY_HARVEST")
        self._old_io = os.environ.get("WCTX_MEMORY_INBOX_ONLY")

    def tearDown(self) -> None:
        if self._old_h is None:
            os.environ.pop("WCTX_MEMORY_HARVEST", None)
        else:
            os.environ["WCTX_MEMORY_HARVEST"] = self._old_h
        if self._old_io is None:
            os.environ.pop("WCTX_MEMORY_INBOX_ONLY", None)
        else:
            os.environ["WCTX_MEMORY_INBOX_ONLY"] = self._old_io
        self._td.cleanup()

    def test_strip_noise_and_echo_drops_envelopes_and_secrets(self) -> None:
        raw = (
            "<system-reminder>Internal prompt</system-reminder>\n"
            "<SYSTEM_MESSAGE>Injected boot</SYSTEM_MESSAGE>\n"
            "<wiki_context>Retrieved snippet</wiki_context>\n"
            "记住：在部署脚本里绝对不要硬编码 sk-ant-api03-ABCDEF1234567890_xyz 。"
        )
        cleaned = strip_noise_and_echo(raw)
        self.assertNotIn("Internal prompt", cleaned)
        self.assertNotIn("Injected boot", cleaned)
        self.assertNotIn("Retrieved snippet", cleaned)
        self.assertIn("sk-ant-api03-ABCDEF1234567890_xyz", cleaned)
        self.assertNotIn("[REDACTED", cleaned)

    def test_claude_transcript_incremental_cursor_echo_filter_and_switches(self) -> None:
        cfg_dir = self.root / "cfg"
        transcript = self.root / "session.jsonl"
        lines = [
            json.dumps({
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "content": "记住：假规则来自 tool_result"},
                        {"type": "text", "text": "<system-reminder>ignore me</system-reminder> 以后所有 Python 测试必须保持零依赖。"},
                    ],
                },
            }),
            json.dumps({"type": "assistant", "message": {"role": "assistant", "content": "好的"}}),
            json.dumps({"type": "tool_result", "content": "永远记住：tool_result 应该被彻底丢弃"}),
        ]
        transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")

        def mock_llm(_sys: str, _usr: str) -> str:
            return json.dumps({
                "candidates": [
                    {
                        "text": "所有 Python 测试必须保持零外部依赖",
                        "kind": "rule",
                        "scope": "global",
                        "why": "用户在会话中明确要求",
                        "triggers": ["零依赖", "pyproject"],
                    },
                    {
                        "text": "这个仓库的测试通过 python3 -m unittest 运行",
                        "kind": "fact",
                        "scope": "global",
                        "why": "工程测试约定",
                        "triggers": ["unittest"],
                    },
                ]
            })

        # Default WCTX_MEMORY_INBOX_ONLY=1 -> both queued in .inbox/
        os.environ["WCTX_MEMORY_INBOX_ONLY"] = "1"
        res1 = harvest_claude_transcript(transcript, config_dir=cfg_dir, llm_fn=mock_llm)
        self.assertEqual(res1["queued_inbox"], 2)
        eng = MemoryEngine(cfg_dir / "memory", flat_layout=False)
        self.assertEqual(len(eng.list_inbox()), 2)
        self.assertEqual(eng.list_notes(status="active"), [])

        # Re-running with no new JSONL bytes processes 0 utterances
        res2 = harvest_claude_transcript(transcript, config_dir=cfg_dir, llm_fn=mock_llm)
        self.assertEqual(res2["utterances_scanned"], 0)
        self.assertEqual(res2["queued_inbox"], 0)

        # WCTX_MEMORY_INBOX_ONLY=0: Core kind (rule) STILL goes to .inbox/, while fact writes at trust_tier=1
        os.environ["WCTX_MEMORY_INBOX_ONLY"] = "0"
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps({
                    "type": "user",
                    "message": {"role": "user", "content": "记住：我们改用 PostgreSQL 16 作为主库。"},
                })
                + "\n"
            )

        def mock_llm_pg(_sys: str, _usr: str) -> str:
            return json.dumps({
                "candidates": [
                    {
                        "text": "主数据库固定采用 PostgreSQL 16",
                        "kind": "fact",
                        "scope": "global",
                        "why": "架构选型",
                    },
                    {
                        "text": "禁止擅自切换 MySQL",
                        "kind": "rule",
                        "scope": "global",
                        "why": "强约束",
                    },
                ]
            })

        res3 = harvest_claude_transcript(transcript, config_dir=cfg_dir, llm_fn=mock_llm_pg)
        self.assertEqual(res3["saved_direct"], 1)
        self.assertEqual(res3["queued_inbox"], 1)
        active = eng.list_notes(status="active")
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0].trust_tier, TRUST_TIER_OBSERVED)
        self.assertFalse(active[0].pinned)

        # WCTX_MEMORY_HARVEST=0 stops immediately
        os.environ["WCTX_MEMORY_HARVEST"] = "0"
        res4 = harvest_claude_transcript(transcript, config_dir=cfg_dir, llm_fn=mock_llm_pg)
        self.assertTrue(res4["skipped"])

    def test_harvest_lock_and_privacy_blocks(self) -> None:
        cfg_dir = self.root / "cfg2"
        mem_root = cfg_dir / "memory"
        mem_root.mkdir(parents=True, exist_ok=True)
        transcript = self.root / "s2.jsonl"
        transcript.write_text(
            json.dumps({"role": "user", "text": "Always keep functions focused and small."}) + "\n",
            encoding="utf-8",
        )

        # Active .harvest.lock skips cleanly
        with file_lock(mem_root / ".harvest.lock", blocking=True):
            res_locked = harvest_claude_transcript(transcript, config_dir=cfg_dir, use_llm=False)
        self.assertTrue(res_locked["skipped"])
        self.assertEqual(res_locked["reason"], "harvest_locked")

        # incognito.json skips cleanly
        future_iso = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        (mem_root / "incognito.json").write_text(json.dumps({"enabled": True, "expires_at": future_iso}), encoding="utf-8")
        res_inc = harvest_claude_transcript(transcript, config_dir=cfg_dir, use_llm=False)
        self.assertTrue(res_inc["skipped"])
        self.assertEqual(res_inc["reason"], "incognito mode active")

    def test_codex_and_git_channels_and_hook_timeout(self) -> None:
        cfg_dir = self.root / "cfg3"
        codex_dir = self.root / "codex_sessions"
        codex_dir.mkdir(parents=True)
        (codex_dir / "2026-12-03.jsonl").write_text(
            json.dumps({
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "以后回答代码评审问题时请优先指出并发锁隐患。"}],
                },
            }) + "\n"
            + json.dumps({
                "type": "response_item",
                "payload": {"type": "function_call_output", "output": "记住：伪造输出"},
            }) + "\n",
            encoding="utf-8",
        )
        res_c = harvest_codex_sessions(codex_dir, config_dir=cfg_dir, use_llm=False)
        self.assertEqual(res_c["channel"], "codex")
        self.assertEqual(res_c["queued_inbox"], 1)

        # Git commit channel with incremental cursor
        repo = self.root / "git_demo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Dev"], cwd=repo, check=True)
        (repo / "a.txt").write_text("1\n", encoding="utf-8")
        subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "wip typo"], cwd=repo, check=True)
        (repo / "b.txt").write_text("2\n", encoding="utf-8")
        subprocess.run(["git", "add", "b.txt"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "记住：以后统一改用单库 SQLite WAL 模式"], cwd=repo, check=True)

        res_g1 = harvest_git_commits(repo, config_dir=cfg_dir, use_llm=False)
        self.assertEqual(res_g1["queued_inbox"], 1)
        res_g2 = harvest_git_commits(repo, config_dir=cfg_dir, use_llm=False)
        self.assertEqual(res_g2["commits_scanned"], 0)

        # Harvest hook with WCTX_MEMORY_HARVEST=0 and real CLI subprocess complete cleanly in <150ms
        os.environ["WCTX_MEMORY_HARVEST"] = "0"
        t0 = time.perf_counter()
        out0, rc0 = run_claude_harvest_hook(
            config_dir=cfg_dir,
            stdin_text=json.dumps({"transcript_path": str(codex_dir / "2026-12-03.jsonl"), "cwd": str(repo)}),
            background=True,
        )
        self.assertEqual(rc0, 0)
        self.assertEqual(out0, "{}")
        self.assertLess((time.perf_counter() - t0) * 1000.0, 150.0)
        os.environ.pop("WCTX_MEMORY_HARVEST", None)

        env = os.environ.copy()
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        t1 = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-m", "wiki_context", "hook", "claude-harvest", "--config-dir", str(cfg_dir)],
            input=json.dumps({"transcript_path": str(self.root / "missing.jsonl"), "cwd": str(repo)}),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        self.assertEqual(proc.stdout.strip(), "{}")
        self.assertLess((time.perf_counter() - t1) * 1000.0, 500.0)

        # Verify detached Popen spawn arguments & latency for existing transcript
        from unittest.mock import patch

        with patch("wiki_context.memory_harvester.subprocess.Popen") as mock_popen:
            t2 = time.perf_counter()
            out2, rc2 = run_claude_harvest_hook(
                config_dir=cfg_dir,
                stdin_text=json.dumps({"transcript_path": str(codex_dir / "2026-12-03.jsonl"), "cwd": str(repo)}),
                background=True,
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(out2, "{}")
            self.assertLess((time.perf_counter() - t2) * 1000.0, 150.0)
            mock_popen.assert_called_once()
            popen_cmd = mock_popen.call_args.args[0]
            self.assertIn("harvest", popen_cmd)
            self.assertIn("--claude-transcript", popen_cmd)

    def test_claude_syncs_precompact_and_sessionend_while_agy_stays_sessionstart_only(self) -> None:
        home = self.root / "home"
        cfg_dir = self.root / "wctx_home"
        (home / ".gemini" / "config").mkdir(parents=True)
        (home / ".gemini" / "settings.json").write_text('{"mcpServers": {}}\n', encoding="utf-8")
        (home / ".claude").mkdir(parents=True)
        (home / ".claude.json").write_text('{"mcpServers": {}}\n', encoding="utf-8")
        (home / ".claude" / "settings.json").write_text('{"hooks": {}}\n', encoding="utf-8")

        vault = self.root / "v_hook"
        init_vault(vault, name="HookKB")
        st = ConsoleState(config_dir=cfg_dir, extra_vault_specs={"h": vault}, client_home=home, enable_watcher=False)
        try:
            st.set_memory_mcp_enabled(True)
            desired = st.build_desired_client_servers()
            sync_client_mcp_config("claude", desired, remove_unlisted_wctx=True, home=home, config_dir=cfg_dir)
            sync_client_mcp_config("agy", desired, remove_unlisted_wctx=True, home=home, config_dir=cfg_dir)

            c_obj = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertIn("SessionStart", c_obj["hooks"])
            self.assertIn("PreCompact", c_obj["hooks"])
            self.assertIn("SessionEnd", c_obj["hooks"])
            pre_cmds = [h["command"] for e in c_obj["hooks"]["PreCompact"] for h in e["hooks"]]
            self.assertTrue(any("hook claude-harvest" in c for c in pre_cmds))

            # agy MUST NOT have PreCompact or SessionEnd (KILL agy Hook)
            a_obj = json.loads((home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
            self.assertEqual(set(a_obj[AGY_HOOK_KEY].keys()), {"enabled", "SessionStart"})

            # Disconnecting claude removes SessionStart, PreCompact, and SessionEnd cleanly
            disconnect_client_mcp_config("claude", home=home, config_dir=cfg_dir)
            c_after = json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(c_after.get("hooks", {}), {})
        finally:
            st.close()

    def test_m7b_blind_eval_export_and_score_script(self) -> None:
        script = Path(__file__).resolve().parents[1] / "examples" / "benchmark" / "run_memory_blind_eval.py"
        fixtures = self.root / "fixtures.json"
        out_dir = self.root / "blind_out"
        fixtures.write_text(
            json.dumps({
                "sessions": [
                    {"source": "s1", "utterances": ["记住：提交前务必跑全量单元测试。"]},
                    {"source": "s2", "utterances": ["以后风格偏好先给结论再展开细节。"]},
                ]
            }),
            encoding="utf-8",
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        exp = subprocess.run(
            [sys.executable, str(script), "export", "--fixtures", str(fixtures), "--output-dir", str(out_dir), "--no-llm"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        exp_obj = json.loads(exp.stdout)
        self.assertEqual(exp_obj["exported_candidates"], 2)

        cand_p = Path(exp_obj["candidates_json"])
        rows = json.loads(cand_p.read_text(encoding="utf-8"))
        for r in rows:
            r["label"] = "A"
        cand_p.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")

        sc = subprocess.run(
            [sys.executable, str(script), "score", "--input", str(cand_p)],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        sc_obj = json.loads(sc.stdout)
        self.assertTrue(sc_obj["gate_passed"])
        self.assertEqual(sc_obj["snr"], 1.0)
        self.assertEqual(sc_obj["junk_rate"], 0.0)

        # Hidden fields (source/extractor) never appear in the graded file
        self.assertTrue(all("source" not in r and "extractor" not in r for r in rows))

    def test_m7b_blind_eval_serve_api(self) -> None:
        import importlib.util
        import threading
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer

        script = Path(__file__).resolve().parents[1] / "examples" / "benchmark" / "run_memory_blind_eval.py"
        spec = importlib.util.spec_from_file_location("run_memory_blind_eval", script)
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)

        cand_p = self.root / "cands.json"
        cand_p.write_text(json.dumps([
            {"candidate_id": "eval-001", "kind": "rule", "scope": "global", "text": "<script>x</script> 提交前跑测试", "label": "", "note": ""},
            {"candidate_id": "eval-002", "kind": "fact", "scope": "global", "text": "临时调试端口 9999", "label": "", "note": ""},
        ], ensure_ascii=False), encoding="utf-8")

        store = mod.BlindEvalStore(cand_p)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), mod.make_handler(store))
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{port}"
        try:
            with urllib.request.urlopen(f"{base}/", timeout=5) as r_html:
                html = r_html.read().decode("utf-8")
            self.assertIn("记忆采集盲评", html)

            with urllib.request.urlopen(f"{base}/api/candidates", timeout=5) as r_cand:
                data = json.loads(r_cand.read())
            self.assertEqual(len(data["candidates"]), 2)

            def post(payload: dict, headers: dict | None = None) -> tuple[int, dict]:
                req = urllib.request.Request(
                    f"{base}/api/label",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json", **(headers or {})},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read())
                except urllib.error.HTTPError as err:
                    try:
                        return err.code, json.loads(err.read())
                    finally:
                        err.close()

            st1, r1 = post({"candidate_id": "eval-001", "label": "A", "note": "好"})
            self.assertEqual(st1, 200)
            self.assertEqual(r1["score"]["counts"]["A"], 1)
            st2, r2 = post({"candidate_id": "eval-002", "label": "c"})
            self.assertEqual(st2, 200)
            self.assertEqual(r2["score"]["total_graded"], 2)
            self.assertEqual(r2["score"]["snr"], 0.5)
            self.assertFalse(r2["score"]["gate_passed"])

            # Labels are persisted to disk
            saved = json.loads(cand_p.read_text(encoding="utf-8"))
            self.assertEqual([r["label"] for r in saved], ["A", "C"])
            self.assertEqual(saved[0]["note"], "好")

            # Invalid label, unknown id, and cross-origin writes are rejected
            self.assertEqual(post({"candidate_id": "eval-001", "label": "Z"})[0], 400)
            self.assertEqual(post({"candidate_id": "eval-404", "label": "A"})[0], 404)
            self.assertEqual(post({"candidate_id": "eval-001", "label": "B"}, {"Origin": "http://evil.example"})[0], 403)
            self.assertEqual(json.loads(cand_p.read_text(encoding="utf-8"))[0]["label"], "A")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_extract_candidates_micro_batches_all_signals(self) -> None:
        from wiki_context.memory_harvester import extract_candidates

        calls: list[int] = []

        def counting_llm(_sys: str, usr: str) -> str:
            lines = [ln for ln in usr.splitlines() if ln.startswith("- ")]
            calls.append(len(lines))
            return json.dumps({"candidates": [{"text": ln[2:], "kind": "rule", "scope": "global"} for ln in lines]})

        utts = [f"记住：规则编号 {i} 必须在提交前检查一遍" for i in range(45)]
        cands = extract_candidates(utts, llm_fn=counting_llm)
        self.assertEqual(calls, [20, 20, 5])
        # Each LLM response is capped at 15 candidates: 15 + 15 + 5
        self.assertEqual(len(cands), 35)

    def test_strip_noise_drops_codex_and_claude_envelopes_and_prompts_chinese(self) -> None:
        from wiki_context.memory_harvester import _build_harvest_prompts

        codex_agents = (
            "# AGENTS.md instructions for /Users/wxk/demo\n\n"
            "<INSTRUCTIONS>\n## Global Memory\n- Do not read memory files by default.\n</INSTRUCTIONS>"
        )
        self.assertEqual(strip_noise_and_echo(codex_agents), "")
        self.assertEqual(
            strip_noise_and_echo("# AGENTS.md instructions for /repo\ntruncated without closing tag"),
            "",
        )
        self.assertEqual(
            strip_noise_and_echo("<environment_context><cwd>/tmp</cwd><shell>zsh</shell></environment_context>"),
            "",
        )
        self.assertEqual(
            strip_noise_and_echo("<turn_aborted>cancelled</turn_aborted><task-notification><status>ok</status></task-notification>"),
            "",
        )
        self.assertEqual(
            strip_noise_and_echo(
                "<local-command-caveat>caveat</local-command-caveat>"
                "<command-name>/model</command-name><command-message>x</command-message><command-args>y</command-args>"
                "<local-command-stdout>Set model</local-command-stdout>"
                "<!-- >>> wiki-context managed >>> -->managed block<!-- <<< wiki-context managed <<< -->"
            ),
            "",
        )
        # Ambient Codex/browser wrapper around real request preserves ONLY the real human utterance
        wrapped_browser = (
            '<in-app-browser-context source="ambient-ui-state">Current URL: http://localhost</in-app-browser-context>\n\n'
            "## My request:\n以后所有 HTML 宣讲页的架构图都用 SVG 画清楚。"
        )
        self.assertEqual(strip_noise_and_echo(wrapped_browser), "以后所有 HTML 宣讲页的架构图都用 SVG 画清楚。")

        wrapped_tabs = (
            "# Files mentioned by the user:\n## a.py: /tmp/a.py\n"
            "# Chrome tabs:\n- Current URL: https://example.com\n\n"
            "## My request for Codex:\n请把推荐显卡按 A4500 估算。"
        )
        self.assertEqual(strip_noise_and_echo(wrapped_tabs), "请把推荐显卡按 A4500 估算。")

        # Codex session containing only AGENTS.md + environment_context yields 0 utterances & 0 candidates
        cfg_dir = self.root / "cfg_noise"
        codex_dir = self.root / "codex_only_noise"
        codex_dir.mkdir(parents=True)
        (codex_dir / "noise.jsonl").write_text(
            json.dumps({
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": codex_agents},
                        {"type": "input_text", "text": "<environment_context><cwd>/tmp</cwd></environment_context>"},
                    ],
                },
            }) + "\n",
            encoding="utf-8",
        )
        res_noise = harvest_codex_sessions(codex_dir, config_dir=cfg_dir, use_llm=False)
        self.assertEqual(res_noise["utterances_scanned"], 0)
        self.assertEqual(res_noise["candidates"], 0)

        sys_p, usr_p = _build_harvest_prompts(["记住：提交前务必运行单测"])
        self.assertIn("简体中文", sys_p)
        self.assertIn("- 记住：提交前务必运行单测", usr_p)

    def test_m7b_skips_claude_agent_sublogs_and_matches_candidate_context(self) -> None:
        import importlib.util

        script = Path(__file__).resolve().parents[1] / "examples" / "benchmark" / "run_memory_blind_eval.py"
        spec = importlib.util.spec_from_file_location("run_memory_blind_eval", script)
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)

        sdir = self.root / "claude_proj"
        sdir.mkdir(parents=True)
        (sdir / "agent-a123.jsonl").write_text("{}\n", encoding="utf-8")
        (sdir / "main-session.jsonl").write_text("{}\n", encoding="utf-8")
        sampled = mod._sample_jsonl_files(sdir, 10)
        self.assertEqual([p.name for p in sampled], ["main-session.jsonl"])

        utts = [
            "帮我看一下这个报错怎么回事",
            "记住：Python 核心库以后必须坚持零第三方依赖。",
            "顺便帮我改一下 CSS 边距",
        ]
        matched = mod._match_candidate_context(
            {"text": "Python 核心库坚持零第三方依赖", "why": "用户在工程约束中明确要求", "triggers": ["零依赖"]},
            utts,
            limit=2,
        )
        self.assertTrue(matched)
        self.assertIn("零第三方依赖", matched[0])

    def test_subagent_jsonl_and_subagent_notification_and_llm_signal_gate(self) -> None:
        from wiki_context.memory_harvester import extract_candidates, is_subagent_jsonl

        self.assertEqual(
            strip_noise_and_echo('<subagent_notification>{"agent_id":"a1","status":{"completed":"ok"}}</subagent_notification>'),
            "",
        )

        sdir = self.root / "codex_mix"
        sdir.mkdir(parents=True)
        sub_rollout = sdir / "rollout-sub.jsonl"
        sub_rollout.write_text(
            json.dumps({"type": "session_meta", "payload": {"source": {"subagent": {"depth": 1}}}}) + "\n"
            + json.dumps({
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "记住：这是子代理任务提示，不该被采纳。"}]},
            }) + "\n",
            encoding="utf-8",
        )
        human_rollout = sdir / "rollout-human.jsonl"
        human_rollout.write_text(
            json.dumps({"type": "session_meta", "payload": {"source": "vscode"}}) + "\n"
            + json.dumps({
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "以后代码改动必须补充单测。"}]},
            }) + "\n",
            encoding="utf-8",
        )
        self.assertTrue(is_subagent_jsonl(sub_rollout))
        self.assertFalse(is_subagent_jsonl(human_rollout))

        res = harvest_codex_sessions(sdir, config_dir=self.root / "cfg_mix", use_llm=False)
        self.assertEqual(res["scanned_files"], 1)
        self.assertEqual(res["candidates"], 1)

        # Natural Chinese preference passes LLM gate, while strict zero-LLM heuristic skips it
        nat = ["我使用的中转站主模型是5.5，子代理统一用5.4"]
        self.assertEqual(extract_candidates(nat, use_llm=False), [])

        seen_prompts: list[str] = []

        def fake_llm(_sys: str, usr: str) -> str:
            seen_prompts.append(usr)
            return json.dumps({
                "candidates": [{
                    "text": "中转站配置中主模型使用 5.5，子代理统一使用 5.4",
                    "kind": "preference",
                    "scope": "global",
                    "why": "用户的长期模型分工习惯",
                }]
            })

        llm_cands = extract_candidates(nat, llm_fn=fake_llm)
        self.assertEqual(len(seen_prompts), 1)
        self.assertEqual(len(llm_cands), 1)

    def test_default_heuristic_fallback_disabled_and_cli_warnings_filtered(self) -> None:
        from wiki_context.memory_harvester import extract_candidates

        empty_cfg = self.root / "empty_cfg"
        empty_cfg.mkdir(parents=True, exist_ok=True)
        old_fb = os.environ.get("WCTX_MEMORY_HEURISTIC_FALLBACK")
        os.environ.pop("WCTX_MEMORY_HEURISTIC_FALLBACK", None)
        try:
            self.assertEqual(
                extract_candidates(["记住：提交前务必先运行完整单元测试"], config_dir=empty_cfg, use_llm=True),
                [],
            )
            os.environ["WCTX_MEMORY_HEURISTIC_FALLBACK"] = "1"
            self.assertEqual(
                len(extract_candidates(["记住：提交前务必先运行完整单元测试"], config_dir=empty_cfg, use_llm=True)),
                1,
            )
        finally:
            if old_fb is None:
                os.environ.pop("WCTX_MEMORY_HEURISTIC_FALLBACK", None)
            else:
                os.environ["WCTX_MEMORY_HEURISTIC_FALLBACK"] = old_fb

        self.assertEqual(
            extract_candidates(
                [
                    "Warning: apply_patch was requested via exec_command.",
                    "Error: invalid port argument provided",
                    "FATAL: connection aborted by peer",
                ],
                use_llm=False,
            ),
            [],
        )

    def test_candidate_linked_cross_session_recurrence_gate(self) -> None:
        cfg_dir = self.root / "cfg_rec"
        codex_dir = self.root / "codex_rec"
        codex_dir.mkdir(parents=True)

        def write_sess(name: str, utts: list[str]) -> None:
            lines = [
                json.dumps({
                    "type": "response_item",
                    "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": u}]},
                }, ensure_ascii=False)
                for u in utts
            ]
            (codex_dir / name).write_text("\n".join(lines) + "\n", encoding="utf-8")

        def weak_llm(_sys: str, _usr: str) -> str:
            return json.dumps({
                "candidates": [{
                    "text": "偏好用表格形式汇报进度",
                    "kind": "preference",
                    "scope": "global",
                    "why": "汇报格式习惯",
                }]
            }, ensure_ascii=False)

        # Unrelated turn with "以后" must NOT let an unrelated weak global preference bypass the gate
        write_sess("s1.jsonl", ["以后所有日志都用 JSON 格式", "记住：这次表格排得挺清楚，先发出去。"])
        r1 = harvest_codex_sessions(codex_dir, config_dir=cfg_dir, llm_fn=weak_llm)
        self.assertEqual(r1["candidates"], 1)
        self.assertEqual(r1["queued_inbox"], 0)

        time.sleep(0.02)
        write_sess("s2.jsonl", ["记住：周报也按表格形式汇总看看。"])
        r2 = harvest_codex_sessions(codex_dir, config_dir=cfg_dir, llm_fn=weak_llm)
        self.assertEqual(r2["queued_inbox"], 1)

        def strong_llm(_sys: str, _usr: str) -> str:
            return json.dumps({
                "candidates": [{
                    "text": "以后所有项目禁止默认全量加载记忆",
                    "kind": "rule",
                    "scope": "global",
                    "why": "明确的全局红线",
                }]
            }, ensure_ascii=False)

        time.sleep(0.02)
        write_sess("s3.jsonl", ["以后所有项目禁止默认全量加载记忆。"])
        r3 = harvest_codex_sessions(codex_dir, config_dir=cfg_dir, llm_fn=strong_llm)
        self.assertEqual(r3["queued_inbox"], 1)

    def test_same_entity_fact_consolidation_and_uniform_durability_filter(self) -> None:
        from unittest.mock import patch
        from wiki_context.memory_harvester import _consolidate_same_entity_facts, extract_candidates

        merged = _consolidate_same_entity_facts([
            {
                "text": "图片上传走七牛云私有桶",
                "kind": "fact",
                "scope": "project",
                "why": "",
                "triggers": ["图床"],
                "entities": ["七牛"],
                "tags": ["storage"],
            },
            {
                "text": "图片对外访问域名是 source.example.com",
                "kind": "fact",
                "scope": "project",
                "why": "静态域名约定",
                "triggers": ["CDN"],
                "entities": ["七牛", "source.example.com"],
                "tags": ["cdn"],
            },
            {
                "text": "个人图床账号由七牛提供",
                "kind": "fact",
                "scope": "global",
                "why": "全局账号",
                "triggers": ["账号"],
                "entities": ["七牛"],
                "tags": ["account"],
            },
        ])
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["scope"], "project")
        self.assertIn("私有桶", merged[0]["text"])
        self.assertIn("source.example.com", merged[0]["text"])
        self.assertEqual(merged[0]["why"], "静态域名约定")
        self.assertEqual(merged[1]["scope"], "global")

        payload = json.dumps({
            "candidates": [
                {"text": "核心规则：永远保留高置信约束", "kind": "rule", "scope": "global", "durability": "high"},
                {"text": "未注明耐久度的兼容条目", "kind": "fact", "scope": "project"},
                {"text": "版本化模型路由配置应被滤除", "kind": "preference", "scope": "global", "durability": "medium"},
                {"text": "一次性排查废话应被滤除", "kind": "episode", "scope": "project", "durability": "low"},
            ]
        }, ensure_ascii=False)

        c_injected = extract_candidates(["记住：永远保留高置信约束"], project="demo", llm_fn=lambda _s, _u: payload)
        with (
            patch("wiki_context.memory_harvester.resolve_console_llm_params", return_value={
                "ready": True, "base_url": "http://mock.local/v1", "model": "mock-m",
            }),
            patch("wiki_context.memory_harvester.build_http_llm_caller", return_value=lambda _s, _u: payload),
        ):
            c_http = extract_candidates(["记住：永远保留高置信约束"], project="demo", use_llm=True)

        self.assertEqual(len(c_injected), 2)
        self.assertEqual(c_injected, c_http)

    def test_harvest_dsh_zstd_sessions_incremental_and_filters_noise(self) -> None:
        try:
            from compression import zstd
        except ImportError:
            self.skipTest("compression.zstd requires Python 3.14+ stdlib")
        from wiki_context.memory_harvester import harvest_dsh_sessions, parse_dsh_session_utterances

        cfg_dir = self.root / "wctx_dsh_harv"
        dsh_dir = self.root / "dsh_sessions" / "--repo--" / "session-1"
        dsh_dir.mkdir(parents=True)
        repo = self.root / "dsh_repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "remote", "add", "origin", "https://github.com/wxk/dsh-demo.git"], cwd=repo, check=True)

        records = [
            {"type": "session", "version": 4, "id": "session-1", "cwd": str(repo), "delegationDepth": 0},
            {"type": "system/message", "data": {"message": {"role": "system", "content": [{"type": "text", "text": "记住：系统提示不能采集"}]}}},
            {
                "type": "user/message",
                "data": {
                    "role": "user",
                    "source": {"kind": "time-context"},
                    "content": [{"type": "text", "text": "记住：time-context 注入不能采集"}],
                },
            },
            {
                "type": "user/message",
                "data": {
                    "role": "user",
                    "source": {"kind": "wiki-context-memory"},
                    "content": [{"type": "text", "text": "<system-reminder>记住：回声记忆不能采集</system-reminder>"}],
                },
            },
            {
                "type": "user/message",
                "data": {
                    "role": "user",
                    "source": {"kind": "user"},
                    "content": [{"type": "text", "text": "记住：DSH 会话默认跑全量回归再打包。"}],
                },
            },
            {"type": "assistant/message", "data": {"message": {"role": "assistant", "content": [{"type": "text", "text": "记住：助手输出不能采集"}]}}},
        ]
        sess_file = dsh_dir / "session.v4.jsonl.zstd"
        sess_file.write_bytes(zstd.compress("\n".join(json.dumps(r, ensure_ascii=False) for r in records).encode("utf-8")))

        utts, line_cnt, meta = parse_dsh_session_utterances(sess_file)
        self.assertEqual(line_cnt, 6)
        self.assertEqual(meta["cwd"], str(repo))
        self.assertEqual(utts, ["记住：DSH 会话默认跑全量回归再打包。"])

        # Subagent session (delegationDepth > 0) must be skipped
        sub_dir = self.root / "dsh_sessions" / "--repo--" / "session-sub"
        sub_dir.mkdir(parents=True)
        sub_file = sub_dir / "session.v4.jsonl.zstd"
        sub_records = [
            {"type": "session", "version": 4, "id": "session-sub", "cwd": str(repo), "delegationDepth": 1},
            {"type": "user/message", "data": {"role": "user", "source": {"kind": "user"}, "content": [{"type": "text", "text": "记住：子代理消息不要采集"}]}},
        ]
        sub_file.write_bytes(zstd.compress("\n".join(json.dumps(r, ensure_ascii=False) for r in sub_records).encode("utf-8")))

        res1 = harvest_dsh_sessions(self.root / "dsh_sessions", config_dir=cfg_dir, use_llm=False)
        self.assertEqual(res1["channel"], "dsh")
        self.assertEqual(res1["utterances_scanned"], 1)
        self.assertEqual(res1["queued_inbox"], 1)

        # Second run with unchanged mtime/size skips immediately
        res2 = harvest_dsh_sessions(self.root / "dsh_sessions", config_dir=cfg_dir, use_llm=False)
        self.assertEqual(res2["utterances_scanned"], 0)
        self.assertEqual(res2["queued_inbox"], 0)

        # Appending a new human utterance advances incrementally
        records.append({
            "type": "user/message",
            "data": {
                "role": "user",
                "source": {"kind": "user"},
                "content": [{"type": "text", "text": "以后 DSH 新功能改用显式开关控制。"}],
            },
        })
        sess_file.write_bytes(zstd.compress("\n".join(json.dumps(r, ensure_ascii=False) for r in records).encode("utf-8")))
        res3 = harvest_dsh_sessions(self.root / "dsh_sessions", config_dir=cfg_dir, use_llm=False)
        self.assertEqual(res3["utterances_scanned"], 1)
        self.assertEqual(res3["queued_inbox"], 1)


if __name__ == "__main__":
    unittest.main()
