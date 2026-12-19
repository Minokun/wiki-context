from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from wiki_context.assistant import (
    AGENT_DINGTALK_TOOL_NAMES,
    AGENT_WRITE_TOOLS,
    CancelToken,
    select_turn_tool_schemas,
)
from wiki_context.assistant_tools import AgentToolExecutor, EvidencePool, KB_READ_LINES_MAX_CHARS
from wiki_context.console import ConsoleState, create_console_server


class TestDingTalkAssistantTools(unittest.TestCase):
    def test_turn_start_tool_freeze(self) -> None:
        base_tools = select_turn_tool_schemas("项目进展如何？", dingtalk_live_ready=False)
        base_names = [t["function"]["name"] for t in base_tools]
        self.assertEqual(base_names, ["kb_context", "kb_read", "kb_search"])

        dt_tools = select_turn_tool_schemas("最近谁 @我 了？", dingtalk_live_ready=True)
        dt_names = [t["function"]["name"] for t in dt_tools]
        for expected in AGENT_DINGTALK_TOOL_NAMES:
            self.assertIn(expected, dt_names)
            self.assertNotIn(expected, AGENT_WRITE_TOOLS)

    def test_executor_truncates_and_scrubs_dingtalk_output(self) -> None:
        pool = EvidencePool()
        secret_tok = "sk-live-ABCDEF1234567890SECRET"
        long_body = ("重要会议结论 " * 600) + f" token={secret_tok}"

        def _fake_dt(tool_name: str, _args: dict, _cancel: CancelToken) -> dict:
            return {
                "items": [
                    {
                        "source": f"dingtalk://{tool_name}/proj",
                        "heading": "项目群讨论",
                        "snippet": long_body,
                        "external_url": "https://alidocs.dingtalk.com/i/nodes/abc",
                    }
                ]
            }

        exec_obj = AgentToolExecutor(
            pool=pool,
            vault_meta={
                "__dingtalk_live__": {
                    "id": "__dingtalk_live__",
                    "name": "钉钉实时",
                    "kind": "local",
                    "sensitive": True,
                }
            },
            force_omit_query=True,
            session_is_sensitive=True,
            dingtalk_live_fn=_fake_dt,
            dingtalk_profile_label="钉钉实时（测试企业）",
        )
        res = exec_obj.execute("dt_chat_search", {"action": "at_me"}, CancelToken())
        self.assertEqual(res["hits_count"], 1)
        self.assertLessEqual(len(res["tool_text"]), KB_READ_LINES_MAX_CHARS)
        self.assertNotIn(secret_tok, res["tool_text"])
        cits, _ = pool.snapshot()
        self.assertEqual(len(cits), 1)
        self.assertEqual(cits[0]["external_url"], "https://alidocs.dingtalk.com/i/nodes/abc")
        self.assertNotIn(secret_tok, cits[0]["snippet"])

    def test_live_tool_cli_flags_and_nested_data_unwrap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = ConsoleState(
                config_dir=Path(tmp) / "cfg",
                client_home=Path(tmp) / "home",
                defer_vault_hydration=True,
                enable_watcher=False,
            )
            state._update_dingtalk_config(
                {"active_profile": "c1:u1", "corp_id": "c1", "corp_name": "TestCorp", "user_name": "Alice"}
            )
            recorded: list[tuple[str, str, list[str]]] = []

            class _FakeRunner:
                def run_json(self, svc: str, sub: str, args: list[str] | None = None, **_kw):
                    recorded.append((svc, sub, list(args or [])))
                    if (svc, sub) == ("chat", "+unread-chats"):
                        return {"ok": True, "data": {"chats": [{"conversationName": "项目群", "content": "有新消息"}]}}
                    if (svc, sub) == ("aisearch", "enterprise"):
                        return {"ok": True, "data": {"results": [{"title": "季度总结", "snippet": "达成目标"}]}}
                    if (svc, sub) == ("doc", "+fetch"):
                        if "--scope" in (args or []) and "full" in (args or []):
                            return {
                                "complete": True,
                                "contractVersion": "doc.content.v1",
                                "status": "success",
                                "content": {
                                    "title": "项目方案",
                                    "markdown": "## 结论\n\n已确认通过。",
                                    "docUrl": "https://alidocs.dingtalk.com/i/nodes/n_full",
                                },
                            }
                        return {"ok": True, "data": {"items": [{"title": "纲要", "content": "第一节"}]}}
                    return {}

            state.dws_runner = _FakeRunner()  # type: ignore[assignment]
            try:
                r1 = state.execute_dingtalk_live_tool("dt_chat_search", {"action": "unread", "limit": 15}, CancelToken())
                self.assertEqual(len(r1["items"]), 1)
                self.assertEqual(recorded[-1], ("chat", "+unread-chats", ["--count", "15"]))

                r2 = state.execute_dingtalk_live_tool("dt_aisearch", {"target": "enterprise", "query": "预算"}, CancelToken())
                self.assertEqual(len(r2["items"]), 1)
                self.assertEqual(recorded[-1], ("aisearch", "enterprise", ["--queries", "预算"]))

                r3 = state.execute_dingtalk_live_tool("dt_doc_read", {"node": "n1", "keyword": "结论"}, CancelToken())
                self.assertEqual(len(r3["items"]), 1)
                self.assertEqual(recorded[-1], ("doc", "+fetch", ["--node", "n1", "--scope", "keyword", "--keyword", "结论"]))

                r4 = state.execute_dingtalk_live_tool("dt_doc_read", {"node": "n_full"}, CancelToken())
                self.assertEqual(len(r4["items"]), 1)
                self.assertEqual(recorded[-1], ("doc", "+fetch", ["--node", "n_full", "--scope", "full"]))
                self.assertEqual(r4["items"][0]["heading"], "项目方案")
                self.assertIn("已确认通过。", r4["items"][0]["snippet"])
                self.assertEqual(r4["items"][0]["external_url"], "https://alidocs.dingtalk.com/i/nodes/n_full")
            finally:
                state.close()

    def test_console_sensitive_pool_blocks_remote_mix_and_allows_dingtalk_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            state = ConsoleState(
                config_dir=cfg_dir,
                client_home=Path(tmp) / "home",
                defer_vault_hydration=True,
                enable_watcher=False,
            )
            # Configure mock assistant LLM runtime + remote vault + active dingtalk profile
            state._update_dingtalk_config(
                {"active_profile": "c1:u1", "corp_id": "c1", "corp_name": "TestCorp", "user_name": "Alice"}
            )
            state.update_assistant_llm_config(
                {
                    "mode": "custom",
                    "base_url": "http://127.0.0.1:11434/v1",
                    "model": "mock-model",
                    "protocol": "openai",
                }
            )
            state._mutate_state(
                lambda tx: (
                    tx.console["vaults"].append(
                        {
                            "id": "rem1",
                            "kind": "remote",
                            "name": "远端库",
                            "gateway_url": "http://127.0.0.1:19999",
                            "remote_vault_id": "rv1",
                        }
                    ),
                    tx.console.setdefault("assistant", {}).setdefault("enabled_vaults", {}).update(
                        {"rem1": {"enabled": True}}
                    ),
                )
            )
            server = create_console_server(state, host="127.0.0.1", port=0)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                boot = json.loads(urllib.request.urlopen(f"{base}/api/bootstrap", timeout=5).read().decode("utf-8"))
                hdrs = {
                    "Content-Type": "application/json",
                    "X-WCTX-CSRF": boot["csrfToken"],
                }

                # 1. Mixing DingTalk live with remote vault must return 403
                req = urllib.request.Request(
                    f"{base}/api/assistant/agent-ask",
                    data=json.dumps(
                        {"vault_ids": ["rem1"], "question": "查一下", "use_dingtalk_live": True}
                    ).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
                err_body = ctx.exception.read().decode("utf-8", errors="replace")
                ctx.exception.close()
                self.assertIn("远端", err_body)

                # 2. DingTalk-only with empty vault_ids passes preflight and enters SSE stream
                # (mock agent_answer so test runs deterministically offline)
                def _fake_agent_answer(**kwargs):
                    assert kwargs.get("dingtalk_live_ready") is True
                    yield ("delta", "测试回复 [1]")
                    yield ("done", {"chars": 8, "llm_called": True, "channel": "agent"})

                req_only = urllib.request.Request(
                    f"{base}/api/assistant/agent-ask",
                    data=json.dumps(
                        {"vault_ids": [], "question": "查最近 @我", "use_dingtalk_live": True}
                    ).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                with mock.patch("wiki_context.console.agent_answer", side_effect=_fake_agent_answer):
                    with urllib.request.urlopen(req_only, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        body_txt = resp.read().decode("utf-8", errors="replace")
                        self.assertIn("event: meta", body_txt)
                        self.assertIn('"incognito": true', body_txt.lower())
                        self.assertIn("__dingtalk_live__", body_txt)
                        self.assertIn("测试回复 [1]", body_txt)
            finally:
                server.shutdown()
                server.server_close()
                state.close()


if __name__ == "__main__":
    unittest.main()
