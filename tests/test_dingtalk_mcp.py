"""Unit tests for the local-only read-only `wiki-dingtalk` MCP server and `clients.py` opt-in wiring."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.clients import (  # noqa: E402
    _extract_config_dir_from_args,
    _extract_dws_home_from_args,
    _format_stdio_mode_args,
    _is_dingtalk_serve_args,
    _is_wctx_entry,
    discover_vaults_from_clients,
    inspect_all_clients,
    render_client_snippet,
    sync_client_mcp_config,
    sync_dingtalk_mcp_clients,
)
from wiki_context.dingtalk_mcp import (  # noqa: E402
    DINGTALK_TOOLS_SPEC,
    SERVER_NAME,
    _classify_conversation_type,
    _make_binary_manager,
    handle_dingtalk_jsonrpc,
)
from wiki_context.dws_client import DWS_READONLY_ALLOWLIST, DwsError  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402


class _MockRunner:
    def __init__(self, handler=None) -> None:
        self.calls: list[tuple[str, str, list[str], str]] = []
        self._handler = handler

    def run_json(self, service: str, subcommand: str, args=None, *, profile: str = "", timeout_sec=None, cwd=None):
        extra = [str(a) for a in (args or [])]
        # Verify every single dispatched command is strictly read-only allowlisted
        assert (service, subcommand) in DWS_READONLY_ALLOWLIST, f"Non-readonly command: {service} {subcommand}"
        self.calls.append((service, subcommand, extra, profile))
        if self._handler is not None:
            return self._handler(service, subcommand, extra, profile)
        return {}


class TestDingTalkMcpServer(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.cfg_dir = Path(self._td.name) / "wctx_cfg"
        self.cfg_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _write_console_profile(self, active_profile: str) -> None:
        (self.cfg_dir / "console.json").write_text(
            json.dumps({"dingtalk": {"active_profile": active_profile}}),
            encoding="utf-8",
        )

    def test_schema_compactness_and_readonly_annotations(self) -> None:
        compact = json.dumps(DINGTALK_TOOLS_SPEC, ensure_ascii=False, separators=(",", ":"))
        self.assertLess(len(compact), 1600, f"Schema too large: {len(compact)} chars")
        self.assertEqual(len(DINGTALK_TOOLS_SPEC), 2)
        self.assertEqual([t["name"] for t in DINGTALK_TOOLS_SPEC], ["dingtalk_search", "dingtalk_read"])
        for tool in DINGTALK_TOOLS_SPEC:
            ann = tool["annotations"]
            self.assertIs(ann["readOnlyHint"], True)
            self.assertIs(ann["destructiveHint"], False)
            self.assertIs(ann["idempotentHint"], True)
            self.assertIs(ann["openWorldHint"], True)

        runner = _MockRunner()
        r_init = handle_dingtalk_jsonrpc(
            runner,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            config_dir=self.cfg_dir,
        )
        assert r_init is not None
        self.assertEqual(r_init["result"]["serverInfo"]["name"], SERVER_NAME)
        self.assertEqual(r_init["result"]["protocolVersion"], "2025-03-26")
        self.assertIn("DWS_ALLOW_SEND=0", r_init["result"]["instructions"])

        self.assertIsNone(
            handle_dingtalk_jsonrpc(runner, {"jsonrpc": "2.0", "method": "notifications/initialized"}, config_dir=self.cfg_dir)
        )
        r_list = handle_dingtalk_jsonrpc(runner, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, config_dir=self.cfg_dir)
        assert r_list is not None
        self.assertEqual(len(r_list["result"]["tools"]), 2)
        self.assertEqual(runner.calls, [])

    def test_profile_resolution_never_picks_first_of_multiple(self) -> None:
        # Active profile in console.json wins without calling profile list
        self._write_console_profile("corpA:u1")
        runner = _MockRunner(lambda s, sub, a, p: {"items": [{"conversationType": "group", "text": "hi"}]})
        resp = handle_dingtalk_jsonrpc(
            runner,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "dingtalk_search", "arguments": {"scope": "groups", "query": "hi"}},
            },
            config_dir=self.cfg_dir,
        )
        assert resp is not None
        self.assertFalse(resp["result"]["isError"])
        self.assertEqual(runner.calls[0][0:2], ("chat", "+search-msg"))
        self.assertEqual(runner.calls[0][3], "corpA:u1")

        # Ambiguous multiple profiles without isOrgCurrent fails closed
        (self.cfg_dir / "console.json").unlink()
        amb_runner = _MockRunner(
            lambda s, sub, a, p: {
                "profiles": [
                    {"corpId": "c1", "userId": "u1", "isOrgCurrent": False},
                    {"corpId": "c2", "userId": "u2", "isOrgCurrent": False},
                ]
            }
            if (s, sub) == ("profile", "list")
            else {}
        )
        r_amb = handle_dingtalk_jsonrpc(
            amb_runner,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "dingtalk_search", "arguments": {"scope": "unread"}},
            },
            config_dir=self.cfg_dir,
        )
        assert r_amb is not None
        self.assertTrue(r_amb["result"]["isError"])
        err = json.loads(r_amb["result"]["content"][0]["text"])
        self.assertEqual(err["reason"], "profile_ambiguous")

        # Unique isOrgCurrent=true succeeds
        cur_runner = _MockRunner(
            lambda s, sub, a, p: {
                "profiles": [
                    {"corpId": "c1", "userId": "u1", "isOrgCurrent": False},
                    {"corpId": "c2", "userId": "u2", "isOrgCurrent": True},
                ]
            }
            if (s, sub) == ("profile", "list")
            else {"chats": [{"name": "项目群"}]}
        )
        r_cur = handle_dingtalk_jsonrpc(
            cur_runner,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "dingtalk_search", "arguments": {"scope": "unread"}},
            },
            config_dir=self.cfg_dir,
        )
        assert r_cur is not None
        self.assertFalse(r_cur["result"]["isError"])
        self.assertEqual(cur_runner.calls[1][3], "c2:u2")

        # Single profile succeeds
        single_runner = _MockRunner(
            lambda s, sub, a, p: [{"corpId": "only", "userId": "u9"}]
            if (s, sub) == ("profile", "list")
            else {"chats": []}
        )
        r_one = handle_dingtalk_jsonrpc(
            single_runner,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "dingtalk_search", "arguments": {"scope": "unread"}},
            },
            config_dir=self.cfg_dir,
        )
        assert r_one is not None
        self.assertFalse(r_one["result"]["isError"])
        self.assertEqual(single_runner.calls[1][3], "only:u9")

    def test_search_groups_dms_filtering_overfetch_and_unfiltered_fallback(self) -> None:
        self._write_console_profile("corp:u1")

        def _handler(svc, sub, args, _prof):
            if (svc, sub) == ("chat", "+search-msg"):
                return {
                    "messages": [
                        {"id": "m1", "conversationType": "GROUP", "text": "群消息1"},
                        {"id": "m2", "conversationType": "single", "text": "单聊消息1"},
                        {"id": "m3", "conversationType": "group", "text": "群消息2"},
                        {"id": "m4", "conversationType": "direct", "text": "单聊消息2"},
                    ],
                    "meta": {"pagination": {"has_more": True, "nextCursor": "cur-2"}},
                }
            if (svc, sub) == ("chat", "+my-groups"):
                return {"groups": [{"conversationId": "g1", "name": "研发群"}]}
            return {}

        runner = _MockRunner(_handler)

        # Groups query over-fetches min(limit*3, 100) and strictly filters GROUP
        r_grp = handle_dingtalk_jsonrpc(
            runner,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "dingtalk_search", "arguments": {"scope": "groups", "query": "消息", "limit": 40}},
            },
            config_dir=self.cfg_dir,
        )
        assert r_grp is not None
        out_grp = json.loads(r_grp["result"]["content"][0]["text"])
        self.assertFalse(out_grp["unfiltered_fallback"])
        self.assertEqual([m["id"] for m in out_grp["items"]], ["m1", "m3"])
        self.assertEqual(out_grp["next_cursor"], "cur-2")
        self.assertTrue(out_grp["has_more"])
        grp_args = runner.calls[0][2]
        self.assertEqual(grp_args[grp_args.index("--limit") + 1], "100")

        # DMs strictly filters single/direct/dm
        r_dm = handle_dingtalk_jsonrpc(
            runner,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "dingtalk_search", "arguments": {"scope": "dms", "query": "消息", "limit": 5}},
            },
            config_dir=self.cfg_dir,
        )
        assert r_dm is not None
        out_dm = json.loads(r_dm["result"]["content"][0]["text"])
        self.assertFalse(out_dm["unfiltered_fallback"])
        self.assertEqual([m["id"] for m in out_dm["items"]], ["m2", "m4"])
        dm_args = runner.calls[1][2]
        self.assertEqual(dm_args[dm_args.index("--limit") + 1], "15")

        # Missing conversationType triggers unfiltered_fallback=True
        no_type_runner = _MockRunner(
            lambda s, sub, a, p: {"messages": [{"id": "x1", "text": "无类型字段"}]}
        )
        r_fb = handle_dingtalk_jsonrpc(
            no_type_runner,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "dingtalk_search", "arguments": {"scope": "dms", "query": "无类型"}},
            },
            config_dir=self.cfg_dir,
        )
        assert r_fb is not None
        out_fb = json.loads(r_fb["result"]["content"][0]["text"])
        self.assertTrue(out_fb["unfiltered_fallback"])
        self.assertEqual([m["id"] for m in out_fb["items"]], ["x1"])

        # Empty-query groups lists via +my-groups
        r_list_g = handle_dingtalk_jsonrpc(
            runner,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "dingtalk_search", "arguments": {"scope": "groups"}},
            },
            config_dir=self.cfg_dir,
        )
        assert r_list_g is not None
        out_lg = json.loads(r_list_g["result"]["content"][0]["text"])
        self.assertEqual(runner.calls[2][0:2], ("chat", "+my-groups"))
        self.assertTrue(out_lg["unfiltered_fallback"])
        self.assertEqual(out_lg["items"][0]["conversationId"], "g1")

    def test_search_at_me_unread_docs_minutes_and_all(self) -> None:
        self._write_console_profile("corp:u1")

        def _handler(svc, sub, args, _prof):
            if (svc, sub) == ("chat", "+at-me"):
                return {"messages": [{"id": "a1"}]}
            if (svc, sub) == ("chat", "+unread-chats"):
                return {"chats": [{"id": "u1"}]}
            if (svc, sub) == ("doc", "+search"):
                return {"docs": [{"nodeId": "d1", "title": "规范"}]}
            if (svc, sub) == ("minutes", "+search"):
                return {"minutes": [{"taskUuid": "t1", "title": "周会"}]}
            if (svc, sub) == ("chat", "+search-msg"):
                raise DwsError("search denied", category="auth", reason="no_scope")
            return {}

        runner = _MockRunner(_handler)
        for scope, expected_sub in [
            ("at_me", ("chat", "+at-me")),
            ("unread", ("chat", "+unread-chats")),
            ("docs", ("doc", "+search")),
            ("minutes", ("minutes", "+search")),
        ]:
            resp = handle_dingtalk_jsonrpc(
                runner,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "dingtalk_search", "arguments": {"scope": scope, "query": "规范"}},
                },
                config_dir=self.cfg_dir,
            )
            assert resp is not None
            self.assertFalse(resp["result"]["isError"])
            self.assertEqual(runner.calls[-1][0:2], expected_sub)

        # scope=all merges partial successes and surfaces partial errors
        r_all = handle_dingtalk_jsonrpc(
            runner,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "dingtalk_search", "arguments": {"scope": "all", "query": "规范"}},
            },
            config_dir=self.cfg_dir,
        )
        assert r_all is not None
        out_all = json.loads(r_all["result"]["content"][0]["text"])
        self.assertEqual({x["_source_kind"] for x in out_all["items"]}, {"doc", "minutes"})
        self.assertEqual(len(out_all["errors"]), 1)
        self.assertEqual(out_all["errors"][0]["source"], "chat")

    def test_read_conversation_info_doc_and_minutes_transcript_fallback(self) -> None:
        self._write_console_profile("corp:u1")

        def _handler(svc, sub, args, _prof):
            if (svc, sub) == ("chat", "+chat-messages"):
                return {
                    "messages": [
                        {"id": "1", "text": "alpha 发布"},
                        {"id": "2", "text": "无关闲聊"},
                    ],
                    "nextPageToken": "c9",
                }
            if (svc, sub) == ("chat", "+conversation-info"):
                return {"conversationId": "cid-1", "title": "项目群", "memberCount": 12}
            if (svc, sub) == ("doc", "+fetch"):
                return {"markdown": "# Spec\n\n内容"}
            if (svc, sub) == ("minutes", "+detail"):
                tid = args[args.index("--id") + 1]
                if tid == "m-with-tx":
                    return {"summary": "S1", "transcript": "00:00 张三: 你好"}
                return {"summary": "S2", "transcript": ""}
            if (svc, sub) == ("minutes", "+transcript"):
                return {"transcript": "00:01 李四: 补充逐字稿"}
            return {}

        runner = _MockRunner(_handler)

        # conversation with start/end/keyword/cursor
        r_conv = handle_dingtalk_jsonrpc(
            runner,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "dingtalk_read",
                    "arguments": {
                        "target_type": "conversation",
                        "id": "cid-1",
                        "keyword": "发布",
                        "start": "2026-12-01T00:00:00+08:00",
                        "end": "2026-12-02T00:00:00+08:00",
                        "limit": 50,
                        "cursor": "c0",
                    },
                },
            },
            config_dir=self.cfg_dir,
        )
        assert r_conv is not None
        out_conv = json.loads(r_conv["result"]["content"][0]["text"])
        self.assertEqual([m["id"] for m in out_conv["messages"]], ["1"])
        self.assertEqual(out_conv["next_cursor"], "c9")
        c_args = runner.calls[0][2]
        self.assertIn("--start", c_args)
        self.assertIn("--end", c_args)
        self.assertIn("--page-token", c_args)

        # conversation_info
        r_info = handle_dingtalk_jsonrpc(
            runner,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "dingtalk_read", "arguments": {"target_type": "conversation_info", "id": "cid-1"}},
            },
            config_dir=self.cfg_dir,
        )
        assert r_info is not None
        self.assertEqual(json.loads(r_info["result"]["content"][0]["text"])["info"]["memberCount"], 12)

        # doc with keyword
        r_doc = handle_dingtalk_jsonrpc(
            runner,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "dingtalk_read", "arguments": {"target_type": "doc", "id": "node-1", "keyword": "Spec"}},
            },
            config_dir=self.cfg_dir,
        )
        assert r_doc is not None
        self.assertIn("--keyword", runner.calls[-1][2])
        self.assertEqual(json.loads(r_doc["result"]["content"][0]["text"])["document"]["markdown"], "# Spec\n\n内容")

        # minutes with transcript present -> no fallback call
        before = len(runner.calls)
        r_m1 = handle_dingtalk_jsonrpc(
            runner,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "dingtalk_read", "arguments": {"target_type": "minutes", "id": "m-with-tx"}},
            },
            config_dir=self.cfg_dir,
        )
        assert r_m1 is not None
        out_m1 = json.loads(r_m1["result"]["content"][0]["text"])
        self.assertFalse(out_m1["transcript_fallback_used"])
        self.assertEqual(len(runner.calls) - before, 1)

        # minutes lacking transcript -> falls back to minutes +transcript
        before = len(runner.calls)
        r_m2 = handle_dingtalk_jsonrpc(
            runner,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "dingtalk_read", "arguments": {"target_type": "minutes", "id": "m-no-tx", "keyword": "逐字稿"}},
            },
            config_dir=self.cfg_dir,
        )
        assert r_m2 is not None
        out_m2 = json.loads(r_m2["result"]["content"][0]["text"])
        self.assertTrue(out_m2["transcript_fallback_used"])
        self.assertEqual(runner.calls[before][0:2], ("minutes", "+detail"))
        self.assertEqual(runner.calls[before + 1][0:2], ("minutes", "+transcript"))
        self.assertIn("补充逐字稿", out_m2["transcript"]["transcript"])
        self.assertTrue(any("补充逐字稿" in s for s in out_m2["keyword_matches"]))

        # Unknown tool is rejected cleanly
        r_bad = handle_dingtalk_jsonrpc(
            runner,
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "chat_send_message", "arguments": {}}},
            config_dir=self.cfg_dir,
        )
        assert r_bad is not None
        self.assertTrue(r_bad["result"]["isError"])

    def test_make_binary_manager_respects_custom_dws_home(self) -> None:
        custom_dws = Path(self._td.name) / "custom_dws_home"
        mgr = _make_binary_manager(self.cfg_dir, dws_home=custom_dws)
        self.assertEqual(mgr.dws_home.resolve(), custom_dws.resolve())
        self.assertEqual(mgr.config_dir.resolve(), self.cfg_dir.resolve())

    def test_real_dws_type_classification_and_mixed_my_groups(self) -> None:
        self.assertEqual(_classify_conversation_type({"type": "COOPERATIVE_GROUP"}), "group")
        self.assertEqual(_classify_conversation_type({"type": "NORMAL_GROUP"}), "group")
        self.assertEqual(_classify_conversation_type({"singleChat": False}), "group")
        self.assertEqual(_classify_conversation_type({"singleChat": True}), "dm")
        self.assertEqual(_classify_conversation_type({"type": "UNKNOWN_TYPE"}), "")

        self._write_console_profile("corp:u1")

        def _handler(svc, sub, args, _prof):
            if (svc, sub) == ("chat", "+my-groups"):
                return {
                    "hasMore": False,
                    "nextCursor": "0",
                    "groups": [
                        {"conversationId": "g1", "name": "普通群", "type": "NORMAL_GROUP"},
                        {"conversationId": "g2", "name": "未知类型群", "type": "UNKNOWN_TYPE"},
                        {"conversationId": "d1", "name": "单聊", "singleChat": True},
                    ],
                }
            return {}

        runner = _MockRunner(_handler)
        resp = handle_dingtalk_jsonrpc(
            runner,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "dingtalk_search", "arguments": {"scope": "groups"}},
            },
            config_dir=self.cfg_dir,
        )
        assert resp is not None
        out = json.loads(resp["result"]["content"][0]["text"])
        self.assertFalse(out["unfiltered_fallback"])
        self.assertFalse(out["has_more"])
        self.assertEqual(out["next_cursor"], "")
        self.assertEqual([g["conversationId"] for g in out["items"]], ["g1", "g2"])


class TestClientsDingTalkMcpWiring(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.home = self.root / "home"
        self.home.mkdir(parents=True)
        (self.home / ".claude.json").write_text('{"mcpServers": {"other": {"command": "/bin/other", "args": []}}}\n', encoding="utf-8")
        (self.home / ".cursor").mkdir(parents=True)
        (self.home / ".codex").mkdir(parents=True)
        (self.home / ".codex" / "config.toml").write_text('[mcp_servers.other]\ncommand = "/bin/other"\nargs = []\n', encoding="utf-8")
        (self.home / ".dsh" / "profiles" / "desktop").mkdir(parents=True)
        (self.home / ".hermes").mkdir(parents=True)
        (self.home / ".hermes" / "config.yaml").write_text("model: test\nmcp_servers:\n  other:\n    command: '/bin/other'\n", encoding="utf-8")
        (self.home / ".config" / "magpie").mkdir(parents=True)
        (self.home / ".config" / "magpie" / "library.json").write_text('{"mcp": [], "applied": {}}\n', encoding="utf-8")
        self.vault = self.root / "v1"
        init_vault(self.vault, name="v1", layout="en")
        self.cfg_dir = self.root / "wctx_cfg"
        self.cfg_dir.mkdir(parents=True)
        self.dws_home = self.root / "custom_dws"
        self.dws_home.mkdir(parents=True)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_args_helpers_and_mode_isolation(self) -> None:
        self.assertTrue(_is_dingtalk_serve_args(["dingtalk", "serve", "--config-dir", "/tmp/c"]))
        self.assertFalse(_is_dingtalk_serve_args(["memory", "serve", "--config-dir", "/tmp/c"]))
        self.assertTrue(_is_wctx_entry("python3", ["dingtalk", "serve"]))

        cfg_s = str(self.cfg_dir.resolve())
        dws_s = str(self.dws_home.resolve())

        dt_args = _format_stdio_mode_args(
            [],
            {"mode": "dingtalk", "config_dir": cfg_s, "dws_home": dws_s},
        )
        self.assertEqual(dt_args, ["dingtalk", "serve", "--config-dir", cfg_s, "--dws-home", dws_s])
        self.assertEqual(_extract_config_dir_from_args(dt_args), cfg_s)
        self.assertEqual(_extract_dws_home_from_args(dt_args), dws_s)
        self.assertEqual(_extract_dws_home_from_args(["--dws-home=/a/b"]), "/a/b")

        # hub and memory must NEVER receive --dws-home even if passed
        for m in ("hub", "memory"):
            m_args = _format_stdio_mode_args(
                [],
                {"mode": m, "config_dir": cfg_s, "dws_home": dws_s},
            )
            self.assertNotIn("--dws-home", m_args)
            self.assertEqual(m_args, [m, "serve", "--config-dir", cfg_s])

    def test_opt_in_sync_preserve_and_remove_across_clients(self) -> None:
        cfg_s = str(self.cfg_dir.resolve())
        dws_s = str(self.dws_home.resolve())

        # First configure vault + memory + hub on JSON (claude), codex, dsh, hermes
        base_servers = [
            {"server_name": "v1", "mode": "stdio", "vault_path": str(self.vault)},
            {"server_name": "wiki-memory", "mode": "memory", "config_dir": cfg_s},
            {"server_name": "wiki-hub", "mode": "hub", "config_dir": cfg_s},
        ]
        for cid in ("claude", "codex", "dsh", "hermes"):
            sync_client_mcp_config(cid, base_servers, remove_unlisted_wctx=True, home=self.home, config_dir=self.cfg_dir)

        # Default: wiki-dingtalk is NOT present
        insp_before = {c["id"]: c for c in inspect_all_clients(home=self.home)}
        for cid in ("claude", "codex", "dsh", "hermes"):
            self.assertNotIn("wiki-dingtalk", insp_before[cid]["configured_servers"])

        # Snippet check for dingtalk mode
        dt_snip = render_client_snippet(
            "claude",
            [{"server_name": "wiki-dingtalk", "mode": "dingtalk", "config_dir": cfg_s, "dws_home": dws_s}],
        )
        self.assertIn("--dws-home", dt_snip)
        self.assertIn("DWS_ALLOW_SEND", dt_snip)

        # Opt-in enable wiki-dingtalk with custom dws_home
        with mock.patch.dict(os.environ, {}, clear=False):
            sync_dingtalk_mcp_clients(
                self.cfg_dir,
                enable=True,
                dws_home=self.dws_home,
                home=self.home,
                client_ids=["claude", "codex", "dsh", "hermes"],
            )

        insp_on = {c["id"]: c for c in inspect_all_clients(home=self.home)}
        for cid in ("claude", "codex", "dsh", "hermes"):
            srvs = insp_on[cid]["configured_servers"]
            self.assertEqual(set(srvs.keys()), {"v1", "wiki-memory", "wiki-hub", "wiki-dingtalk"})
            dt_info = srvs["wiki-dingtalk"]
            self.assertEqual(dt_info["mode"], "dingtalk")
            self.assertEqual(dt_info["vault_path"], "")
            self.assertEqual(_extract_config_dir_from_args(dt_info["args"]), cfg_s)
            self.assertEqual(_extract_dws_home_from_args(dt_info["args"]), dws_s)
            # hub and memory stay clean of --dws-home
            self.assertNotIn("--dws-home", srvs["wiki-memory"]["args"])
            self.assertNotIn("--dws-home", srvs["wiki-hub"]["args"])

        # DSH re-render with remove_unlisted_wctx=False preserves --config-dir AND --dws-home
        sync_client_mcp_config(
            "dsh",
            [{"server_name": "v1", "mode": "stdio", "vault_path": str(self.vault)}],
            remove_unlisted_wctx=False,
            home=self.home,
            config_dir=self.cfg_dir,
        )
        dsh_text = (self.home / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml").read_text(encoding="utf-8")
        self.assertIn("wctx-memory-bootstrap", dsh_text)
        insp_dsh = {c["id"]: c for c in inspect_all_clients(home=self.home)}["dsh"]["configured_servers"]
        self.assertEqual(_extract_config_dir_from_args(insp_dsh["wiki-dingtalk"]["args"]), cfg_s)
        self.assertEqual(_extract_dws_home_from_args(insp_dsh["wiki-dingtalk"]["args"]), dws_s)
        self.assertNotIn("--dws-home", insp_dsh["wiki-memory"]["args"])
        self.assertNotIn("--dws-home", insp_dsh["wiki-hub"]["args"])

        # discover_vaults_from_clients ignores wiki-dingtalk
        self.assertEqual([d["id"] for d in discover_vaults_from_clients(home=self.home)], ["v1"])

        # Opt-out remove deletes ONLY wiki-dingtalk, leaving v1, wiki-memory, wiki-hub, and third-party "other"
        sync_dingtalk_mcp_clients(
            self.cfg_dir,
            enable=False,
            home=self.home,
            client_ids=["claude", "codex", "dsh", "hermes"],
        )
        insp_off = {c["id"]: c for c in inspect_all_clients(home=self.home)}
        for cid in ("claude", "codex", "dsh", "hermes"):
            srvs = insp_off[cid]["configured_servers"]
            self.assertEqual(set(srvs.keys()), {"v1", "wiki-memory", "wiki-hub"})
        claude_obj = json.loads((self.home / ".claude.json").read_text(encoding="utf-8"))
        self.assertIn("other", claude_obj["mcpServers"])
        codex_text = (self.home / ".codex" / "config.toml").read_text(encoding="utf-8")
        self.assertIn("[mcp_servers.other]", codex_text)
        hermes_text = (self.home / ".hermes" / "config.yaml").read_text(encoding="utf-8")
        self.assertIn("other:", hermes_text)
        magpie_obj = json.loads((self.home / ".config" / "magpie" / "library.json").read_text(encoding="utf-8"))
        self.assertNotIn("wiki-dingtalk", [m["name"] for m in magpie_obj["mcp"]])


if __name__ == "__main__":
    unittest.main()
