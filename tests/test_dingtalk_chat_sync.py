from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from wiki_context.config import VaultConfig
from wiki_context.dingtalk_chat_sync import (
    HARD_SHARD_BYTES,
    SOFT_SHARD_BYTES,
    WAL_DB_FILENAME,
    list_dingtalk_groups,
    redact_vault_dingtalk_files,
    sync_dingtalk_chat_to_vault,
)
from wiki_context.dws_client import DwsError
from wiki_context.indexer import extract_doc_meta
from wiki_context.scaffold import init_vault
from wiki_context.time_utils import SHANGHAI_TZ


def _ms(iso_str: str) -> int:
    return int(datetime.fromisoformat(iso_str).replace(tzinfo=SHANGHAI_TZ).timestamp() * 1000)


class _MockChatRunner:
    def __init__(
        self,
        *,
        list_all_pages: list[dict] | None = None,
        list_all_error: Exception | None = None,
        groups_payload: dict | None = None,
        conv_info_map: dict[str, dict] | None = None,
        group_messages_map: dict[str, dict] | None = None,
    ) -> None:
        self.list_all_pages = list_all_pages if list_all_pages is not None else []
        self.list_all_error = list_all_error
        self.groups_payload = groups_payload or {"groups": [], "complete": True}
        self.conv_info_map = conv_info_map or {}
        self.group_messages_map = group_messages_map or {}
        self.calls: list[tuple[str, str, list[str]]] = []

    def run_json(self, service: str, subcommand: str, args: list[str] | None = None, **_kw):
        extra = list(args or [])
        self.calls.append((service, subcommand, extra))
        if (service, subcommand) == ("auth", "status"):
            return {"authenticated": True, "token_valid": True}
        if (service, subcommand) == ("chat", "message"):
            if self.list_all_error is not None:
                raise self.list_all_error
            if "--cursor" in extra:
                idx = int(extra[extra.index("--cursor") + 1].lstrip("p"))
                return self.list_all_pages[idx]
            return self.list_all_pages[0] if self.list_all_pages else {"messages": [], "complete": True}
        if (service, subcommand) == ("chat", "+my-groups"):
            return self.groups_payload
        if (service, subcommand) == ("chat", "+conversation-info"):
            flag = "--group" if "--group" in extra else "--conversation-id"
            cid = extra[extra.index(flag) + 1]
            return self.conv_info_map.get(cid, {})
        if (service, subcommand) == ("chat", "+chat-messages"):
            flag = "--group" if "--group" in extra else "--conversation-id"
            cid = extra[extra.index(flag) + 1]
            val = self.group_messages_map.get(cid, {"messages": [], "complete": True})
            if isinstance(val, list):
                if "--page-token" in extra:
                    tok = extra[extra.index("--page-token") + 1]
                    idx = int(tok.lstrip("t"))
                    return val[idx]
                if "--cursor" in extra:
                    tok = extra[extra.index("--cursor") + 1]
                    idx = int(tok.lstrip("p"))
                    return val[idx]
                return val[0] if val else {"messages": [], "complete": True}
            return val
        raise AssertionError(f"Unexpected call: {service} {subcommand} {extra}")


class TestDingTalkChatSync(unittest.TestCase):
    def test_group_only_filter_metadata_budget_noise_burst_merge_and_wal(self) -> None:
        long_group = "弓网接触网智能检测与网轨隧综合运维算法研发讨论大群"
        self.assertEqual(len(long_group), 25)
        msgs = [
            # DM message MUST be dropped and counted
            {
                "msgId": "dm1",
                "conversationId": "cid_dm_001",
                "conversationType": "dm",
                "conversationName": "私聊",
                "sentAt": _ms("2026-12-20T09:00:00"),
                "senderName": "秘密人",
                "content": "绝对不能入群库",
            },
            # Pure noise reaction MUST be dropped
            {
                "msgId": "n1",
                "conversationId": "cid_grp_12345678",
                "conversationType": "group",
                "conversationName": long_group,
                "sentAt": _ms("2026-12-20T09:05:00"),
                "senderName": "张三",
                "content": "[赞]",
            },
            # Burst 1: same sender within 120s -> merged
            {
                "msgId": "m1",
                "conversationId": "cid_grp_12345678",
                "conversationType": "group",
                "conversationName": long_group,
                "sentAt": _ms("2026-12-20T09:10:00"),
                "senderName": "张三",
                "content": "版本 v2.4.1 已部署，耗时 320ms。",
            },
            {
                "msgId": "m2",
                "conversationId": "cid_grp_12345678",
                "conversationType": "group",
                "conversationName": long_group,
                "sentAt": _ms("2026-12-20T09:11:30"),
                "senderName": "张三",
                "content": "补充：工单 ENG-42 金额 ¥12000，api_key=sk-proj-1234567890abcdef123456",
            },
            # @all message MUST be preserved even if short
            {
                "msgId": "m3",
                "conversationId": "cid_grp_12345678",
                "conversationType": "GROUP",
                "conversationName": long_group,
                "sentAt": _ms("2026-12-20T09:14:00"),
                "senderName": "李四",
                "content": "@all 收到请回复",
            },
            # New topic after >= 30 min gap
            {
                "msgId": "m4",
                "conversationId": "cid_grp_12345678",
                "conversationType": "group",
                "conversationName": long_group,
                "sentAt": _ms("2026-12-20T10:00:00"),
                "senderName": "王五",
                "content": "第二个议题：明天评审千机模型。",
            },
        ]
        runner = _MockChatRunner(list_all_pages=[{"messages": msgs, "complete": True}])
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_chat"
            init_vault(vdir, layout="zh", name="群聊知识库")
            rep = sync_dingtalk_chat_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                vault_dir=vdir,
                chat_scope_mode="all_groups",
                sensitive=False,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=False,
            )
            self.assertEqual(rep["status"], "SUCCEEDED")
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["fetch_mode"], "list_all")
            self.assertEqual(rep["dm_skipped_count"], 1)
            self.assertEqual(rep["synced_count"], 4)
            self.assertEqual(rep["shards_written"], 1)

            cfg = VaultConfig.load(vdir)
            shard_files = list((cfg.sources_root / "groups").rglob("*.md"))
            self.assertEqual(len(shard_files), 1)
            md = shard_files[0].read_text(encoding="utf-8")
            self.assertNotIn("绝对不能入群库", md)
            self.assertNotIn("[赞]", md)
            self.assertNotIn("<!--", md)
            self.assertIn("sk-proj-1234567890abcdef123456", md)  # sensitive=False keeps plaintext
            self.assertIn("redaction_count: 0", md)
            self.assertIn("@all 收到请回复", md)
            self.assertIn("## 当日概览与关键数值", md)
            self.assertIn("v2.4.1", md)
            self.assertIn("## 话题与时间线", md)
            # Two H3 blocks separated by >= 30min gap
            h3_lines = [ln for ln in md.splitlines() if ln.startswith("### ")]
            self.assertEqual(len(h3_lines), 2)
            # Burst merge: m1 and m2 share one bullet starting at 09:10
            self.assertIn("- **09:10 张三**：版本 v2.4.1", md)
            self.assertNotIn("- **09:11 张三**：", md)

            # Verify 5-key inner YAML & extract_doc_meta() with both bare and outer-wrapped frontmatter
            fm = md.splitlines()[1:6]
            self.assertEqual(len(fm), 5)
            for forbidden in ("title:", "source:", "date:", "author:", "version:", "source_hash:", "converter:"):
                self.assertFalse(any(ln.startswith(forbidden) for ln in fm), forbidden)

            outer = (
                '---\nsource: "史料/groups/x.md"\nsource_hash: "h"\nconverted_at: "2026-12-21T10:00:00+08:00"\nconverter: "passthrough"\n---\n\n'
            )
            for txt in (md, outer + md):
                meta = extract_doc_meta(txt)
                self.assertIsNotNone(meta)
                assert meta is not None
                ft = meta["fields_text"]
                for k in ("Source=", "Published=", "Author=", "Standard="):
                    self.assertIn(k, ft, f"Missing {k} for 25-char Chinese group: {meta}")
                self.assertLessEqual(len(ft), 106)

            # Verify SQLite WAL schema, permissions, and absence of line numbers
            wal_path = vdir / WAL_DB_FILENAME
            self.assertTrue(wal_path.is_file())
            if os.name != "nt":
                self.assertEqual(wal_path.stat().st_mode & 0o777, 0o600)
            con = sqlite3.connect(str(wal_path))
            try:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                for req in ("messages", "cursors", "conversations", "digest_runs"):
                    self.assertIn(req, tables)
                cols = {r[1] for r in con.execute("PRAGMA table_info(messages)").fetchall()}
                self.assertNotIn("line_no", cols)
                self.assertNotIn("start_line", cols)
                self.assertTrue({"conversation_id", "msg_id", "shard_rel", "section_key", "edit_version", "recalled", "content_hash"}.issubset(cols))
            finally:
                con.close()

    def test_entitlement_fallback_verifies_group_type_and_list_groups(self) -> None:
        runner = _MockChatRunner(
            list_all_error=DwsError("permission denied for list-all", category="auth", reason="forbidden"),
            groups_payload={
                "groups": [
                    {"conversationId": "g_ok", "name": "研发群", "memberCount": 12},
                    {"conversationId": "dm_bad", "name": "私聊", "conversationType": "dm"},
                ],
                "complete": True,
            },
            conv_info_map={
                "g_ok": {"data": {"conversationId": "g_ok", "name": "研发群", "conversationType": "group"}},
                "dm_bad": {"data": {"conversationId": "dm_bad", "conversationType": "dm"}},
            },
            group_messages_map={
                "g_ok": {
                    "messages": [
                        {
                            "msgId": "gm1",
                            "sentAt": _ms("2026-12-20T11:00:00"),
                            "senderName": "Alice",
                            "content": "fallback OK",
                        }
                    ],
                    "complete": True,
                }
            },
        )
        g_res = list_dingtalk_groups(runner, profile="c1:u1", request_interval=0, sleep_fn=lambda _s: None)  # type: ignore[arg-type]
        self.assertTrue(g_res["complete"])
        self.assertEqual([g["conversation_id"] for g in g_res["groups"]], ["g_ok"])

        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_fb"
            init_vault(vdir, layout="zh", name="回退测试")
            rep = sync_dingtalk_chat_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                vault_dir=vdir,
                chat_scope_mode="all_groups",
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep["fetch_mode"], "per_group_fallback")
            self.assertEqual(rep["status"], "SUCCEEDED")
            self.assertEqual(rep["synced_count"], 1)
            shard = next((VaultConfig.load(vdir).sources_root / "groups").rglob("*.md")).read_text(encoding="utf-8")
            self.assertIn("fallback OK", shard)

    def test_edit_recall_recompute_rolling_shards_and_redact_helper(self) -> None:
        base_ts = _ms("2026-12-20T09:00:00")
        page1 = {
            "messages": [
                {
                    "msgId": "e1",
                    "conversationId": "cid_edit",
                    "conversationType": "group",
                    "conversationName": "核心群",
                    "sentAt": base_ts,
                    "senderName": "张三",
                    "content": "初始版本 v1.0.0",
                },
                {
                    "msgId": "r1",
                    "conversationId": "cid_edit",
                    "conversationType": "group",
                    "conversationName": "核心群",
                    "sentAt": base_ts + 30_000,
                    "senderName": "李四",
                    "content": "secret token sk-proj-99998888777766665555",
                },
            ],
            "complete": True,
        }
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_edit"
            init_vault(vdir, layout="zh", name="编辑撤回测试")
            runner1 = _MockChatRunner(list_all_pages=[page1])
            rep1 = sync_dingtalk_chat_to_vault(
                runner1,  # type: ignore[arg-type]
                profile="c1:u1",
                vault_dir=vdir,
                chat_scope_mode="allowlist",
                conversation_ids=("cid_edit",),
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep1["synced_count"], 2)

            # Edit e1 and recall r1
            page2 = {
                "messages": [
                    {
                        "msgId": "e1",
                        "conversationId": "cid_edit",
                        "conversationType": "group",
                        "conversationName": "核心群",
                        "sentAt": base_ts,
                        "senderName": "张三",
                        "content": "修订版本 v1.2.3 api_key=sk-proj-1234567890abcdef123456",
                        "editVersion": 2,
                    },
                    {
                        "msgId": "r1",
                        "conversationId": "cid_edit",
                        "conversationType": "group",
                        "conversationName": "核心群",
                        "sentAt": base_ts + 30_000,
                        "senderName": "李四",
                        "recalled": True,
                    },
                ],
                "complete": True,
            }
            runner2 = _MockChatRunner(list_all_pages=[page2])
            rep2 = sync_dingtalk_chat_to_vault(
                runner2,  # type: ignore[arg-type]
                profile="c1:u1",
                vault_dir=vdir,
                chat_scope_mode="allowlist",
                conversation_ids=("cid_edit",),
                force=True,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep2["synced_count"], 2)
            shard_p = next((VaultConfig.load(vdir).sources_root / "groups").rglob("*.md"))
            md_after = shard_p.read_text(encoding="utf-8")
            self.assertIn("修订版本 v1.2.3", md_after)
            self.assertIn("[消息已撤回 09:00]", md_after)
            self.assertIn("撤回：1", md_after)
            self.assertIn("sk-proj-1234567890abcdef123456", md_after)

            # Run redact_vault_dingtalk_files helper -> scrubs both Markdown and WAL
            r_rep = redact_vault_dingtalk_files(vdir, expected_redaction_epoch=0)
            self.assertTrue(r_rep["ok"])
            self.assertGreaterEqual(r_rep["files_redacted"], 1)
            self.assertGreaterEqual(r_rep["wal_rows_redacted"], 1)
            self.assertNotIn("sk-proj-1234567890abcdef123456", shard_p.read_text(encoding="utf-8"))
            con = sqlite3.connect(str(vdir / WAL_DB_FILENAME))
            try:
                bodies = [r[0] for r in con.execute("SELECT body FROM messages").fetchall()]
                self.assertFalse(any("sk-proj-1234567890abcdef123456" in b for b in bodies))
            finally:
                con.close()

            # Epoch mismatch aborts redaction cleanly
            (vdir / "vault.json").write_text(
                json.dumps({**json.loads((vdir / "vault.json").read_text(encoding="utf-8")), "redaction_epoch": 5}),
                encoding="utf-8",
            )
            r_abort = redact_vault_dingtalk_files(vdir, expected_redaction_epoch=0)
            self.assertFalse(r_abort["ok"])
            self.assertTrue(r_abort["aborted"])

    def test_pre_append_rolling_shards_soft_limit(self) -> None:
        # Construct 6 topics spaced 35 min apart, ~300 KiB each (~1.8 MiB total) -> rolls into _p01.md and _p02.md
        big_line = "测" * 1000  # ~3000 UTF-8 bytes
        msgs = []
        base = datetime(2026, 12, 20, 8, 0, 0, tzinfo=SHANGHAI_TZ)
        for t_idx in range(6):
            ts = int((base + timedelta(minutes=35 * t_idx)).timestamp() * 1000)
            body = "\n".join([big_line] * 100)  # ~300 KiB per topic
            msgs.append(
                {
                    "msgId": f"big_{t_idx}",
                    "conversationId": "cid_big",
                    "conversationType": "group",
                    "conversationName": "大流量群",
                    "sentAt": ts,
                    "senderName": "机器人",
                    "content": body,
                }
            )
        runner = _MockChatRunner(list_all_pages=[{"messages": msgs, "complete": True}])
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_roll"
            init_vault(vdir, layout="zh", name="分片测试")
            rep = sync_dingtalk_chat_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                vault_dir=vdir,
                chat_scope_mode="all_groups",
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep["status"], "SUCCEEDED")
            self.assertGreaterEqual(rep["shards_written"], 2)
            shards = sorted((VaultConfig.load(vdir).sources_root / "groups").rglob("*.md"))
            self.assertGreaterEqual(len(shards), 2)
            for sf in shards:
                sz = sf.stat().st_size
                self.assertLessEqual(sz, HARD_SHARD_BYTES, f"Shard {sf.name} exceeded hard cap: {sz}")
            self.assertLessEqual(shards[0].stat().st_size, SOFT_SHARD_BYTES)

            con = sqlite3.connect(str(vdir / WAL_DB_FILENAME))
            try:
                shard_rels = {r[0] for r in con.execute("SELECT shard_rel FROM messages").fetchall()}
                self.assertGreaterEqual(len(shard_rels), 2)
            finally:
                con.close()

    def test_topic_split_under_130_lines(self) -> None:
        base_ts = _ms("2026-12-20T14:00:00")
        msgs = [
            {
                "msgId": f"ln_{i}",
                "conversationId": "cid_lines",
                "conversationType": "group",
                "conversationName": "长讨论群",
                "sentAt": base_ts + i * 1000,
                "senderName": f"成员{i % 4}",
                "content": f"第 {i} 条消息讨论细节。",
            }
            for i in range(240)
        ]
        runner = _MockChatRunner(list_all_pages=[{"messages": msgs, "complete": True}])
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_lines"
            init_vault(vdir, layout="zh", name="切块测试")
            sync_dingtalk_chat_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                vault_dir=vdir,
                chat_scope_mode="all_groups",
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            md = next((VaultConfig.load(vdir).sources_root / "groups").rglob("*.md")).read_text(encoding="utf-8")
            self.assertIn("(续1)", md)
            t_body = md.split("## 话题与时间线", 1)[1]
            sections = [s for s in t_body.split("\n### ") if s.strip()]
            self.assertGreaterEqual(len(sections), 3)
            for sec in sections:
                self.assertLessEqual(len(sec.splitlines()) + 1, 130)

    def test_cursor_overlap_and_epoch_fence_abort(self) -> None:
        first_ts = _ms("2026-12-20T12:00:00")
        page = {
            "messages": [
                {
                    "msgId": "c1",
                    "conversationId": "cid_cur",
                    "conversationType": "group",
                    "conversationName": "游标群",
                    "sentAt": first_ts,
                    "senderName": "张三",
                    "content": "首条消息",
                }
            ],
            "complete": True,
        }
        runner = _MockChatRunner(list_all_pages=[page])
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_cur"
            init_vault(vdir, layout="zh", name="游标测试")
            sync_dingtalk_chat_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                vault_dir=vdir,
                chat_scope_mode="all_groups",
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            # Second incremental sync should pass --start <= high_water - 5 min
            runner2 = _MockChatRunner(list_all_pages=[{"messages": [], "complete": True}])
            sync_dingtalk_chat_to_vault(
                runner2,  # type: ignore[arg-type]
                profile="c1:u1",
                vault_dir=vdir,
                chat_scope_mode="all_groups",
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            la_call = next(args for svc, sub, args in runner2.calls if (svc, sub) == ("chat", "message"))
            start_arg = la_call[la_call.index("--start") + 1]
            self.assertEqual(start_arg, "2026-12-20T11:55:00+08:00")

            # Epoch mismatch aborts cleanly without writing
            (vdir / "vault.json").write_text(
                json.dumps({**json.loads((vdir / "vault.json").read_text(encoding="utf-8")), "redaction_epoch": 3}),
                encoding="utf-8",
            )
            rep_ab = sync_dingtalk_chat_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                vault_dir=vdir,
                chat_scope_mode="all_groups",
                expected_redaction_epoch=1,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertFalse(rep_ab["ok"])
            self.assertTrue(rep_ab["aborted"])
            self.assertEqual(rep_ab["error_reason"], "redaction_epoch_changed")

    def test_real_dws_payload_shapes_groups_list_all_and_conv_info(self) -> None:
        class _PagedGroupsRunner(_MockChatRunner):
            def __init__(self, pages: list[dict]) -> None:
                super().__init__()
                self._pages = pages

            def run_json(self, service: str, subcommand: str, args: list[str] | None = None, **_kw):
                extra = list(args or [])
                self.calls.append((service, subcommand, extra))
                if (service, subcommand) == ("auth", "status"):
                    return {"authenticated": True, "token_valid": True}
                if (service, subcommand) == ("chat", "+my-groups"):
                    if "--cursor" in extra:
                        cur = extra[extra.index("--cursor") + 1]
                        if cur == "1740622095164":
                            return self._pages[1]
                    return self._pages[0]
                return super().run_json(service, subcommand, args, **_kw)

        g_runner = _PagedGroupsRunner(
            [
                {
                    "complete": False,
                    "hasMore": True,
                    "nextCursor": 1740622095164,
                    "groups": [
                        {"conversationId": "g_norm", "name": "普通群", "type": "NORMAL_GROUP", "memberCount": 802},
                        {"conversationId": "g_int", "name": "内部群", "type": "INTERNAL_GROUP", "memberCount": 12},
                        {"conversationId": "dm_explicit", "name": "单聊", "type": "SINGLE_CHAT", "singleChat": True},
                    ],
                },
                {
                    "complete": True,
                    "hasMore": False,
                    "nextCursor": "0",
                    "groups": [
                        {"conversationId": "g_coop", "name": "协作群", "type": "COOPERATIVE_GROUP", "memberCount": 6},
                        {"conversationId": "g_unk", "name": "通知群", "type": "UNKNOWN_TYPE", "memberCount": 4},
                    ],
                },
            ]
        )
        g_res = list_dingtalk_groups(g_runner, profile="c1:u1", request_interval=0, sleep_fn=lambda _s: None)  # type: ignore[arg-type]
        self.assertTrue(g_res["complete"])
        self.assertEqual(
            [g["conversation_id"] for g in g_res["groups"]],
            ["g_norm", "g_int", "g_coop", "g_unk"],
        )
        self.assertEqual(g_runner.calls[2][2], ["--cursor", "1740622095164"])

        # Real nested result.conversationMessagesList payload from `dws chat message list-all`
        list_all_real = {
            "arguments": [],
            "success": True,
            "result": {
                "hasMore": False,
                "nextCursor": "",
                "conversationMessagesList": [
                    {
                        "openConversationId": "cid_real_grp",
                        "singleChat": False,
                        "title": "宁波弓网项目群",
                        "messages": [
                            {
                                "messageId": "m_real_1",
                                "messageType": "text",
                                "createTime": "2026-12-21 16:48:59",
                                "sender": "工控助手",
                                "text": "磨耗报警已恢复",
                                "content": '{"rawJson":"should_not_win"}',
                            }
                        ],
                    },
                    {
                        "openConversationId": "cid_real_dm",
                        "singleChat": True,
                        "title": "私聊窗口",
                        "messages": [
                            {
                                "messageId": "m_real_dm",
                                "messageType": "text",
                                "createTime": "2026-12-21 16:50:00",
                                "sender": "某人",
                                "text": "私聊内容禁止入库",
                                "content": "私聊内容禁止入库",
                            }
                        ],
                    },
                ],
            },
        }
        la_runner = _MockChatRunner(list_all_pages=[list_all_real])
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_real_la"
            init_vault(vdir, layout="zh", name="真实格式测试")
            rep = sync_dingtalk_chat_to_vault(
                la_runner,  # type: ignore[arg-type]
                profile="c1:u1",
                vault_dir=vdir,
                chat_scope_mode="all_groups",
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep["status"], "SUCCEEDED")
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["synced_count"], 1)
            self.assertEqual(rep["dm_skipped_count"], 1)
            md = next((VaultConfig.load(vdir).sources_root / "groups").rglob("*.md")).read_text(encoding="utf-8")
            self.assertIn("磨耗报警已恢复", md)
            self.assertNotIn("should_not_win", md)
            self.assertNotIn("私聊内容禁止入库", md)
            con = sqlite3.connect(str(vdir / WAL_DB_FILENAME))
            try:
                hw = con.execute("SELECT high_water_ms FROM cursors WHERE scope_key = 'all_groups'").fetchone()
                self.assertIsNotNone(hw)
                self.assertEqual(hw[0], _ms("2026-12-21T16:48:59"))
            finally:
                con.close()

        # Fallback: +conversation-info (--group, result.conversationInfo.singleChat) + +chat-messages (--page-token)
        fb_runner = _MockChatRunner(
            list_all_error=DwsError("permission denied for list-all", category="auth", reason="forbidden"),
            groups_payload={
                "groups": [
                    {"conversationId": "cid_unk_grp", "name": "", "type": "UNKNOWN_TYPE"},
                    {"conversationId": "cid_unk_dm", "name": "秘密", "type": "UNKNOWN_TYPE"},
                ],
                "complete": True,
            },
            conv_info_map={
                "cid_unk_grp": {
                    "success": True,
                    "result": {
                        "conversationInfo": {
                            "openConversationId": "cid_unk_grp",
                            "singleChat": False,
                            "title": "核验后的真实群",
                        }
                    },
                },
                "cid_unk_dm": {
                    "success": True,
                    "result": {
                        "conversationInfo": {
                            "openConversationId": "cid_unk_dm",
                            "singleChat": True,
                            "title": "核验后的私聊",
                        }
                    },
                },
            },
            group_messages_map={
                "cid_unk_grp": [
                    {
                        "messages": [
                            {
                                "messageId": "fb_p1",
                                "createTime": "2026-12-21 10:00:00",
                                "sender": "Alice",
                                "text": "第一页消息",
                            }
                        ],
                        "complete": False,
                        "hasMore": True,
                        "nextPageToken": "t1",
                    },
                    {
                        "messages": [
                            {
                                "messageId": "fb_p2",
                                "createTime": "2026-12-21 10:05:00",
                                "sender": "Bob",
                                "text": "第二页消息",
                            }
                        ],
                        "complete": True,
                        "hasMore": False,
                        "nextPageToken": "",
                    },
                ]
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_real_fb"
            init_vault(vdir, layout="zh", name="真实回退测试")
            rep_fb = sync_dingtalk_chat_to_vault(
                fb_runner,  # type: ignore[arg-type]
                profile="c1:u1",
                vault_dir=vdir,
                chat_scope_mode="all_groups",
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep_fb["fetch_mode"], "per_group_fallback")
            self.assertEqual(rep_fb["status"], "SUCCEEDED")
            self.assertEqual(rep_fb["synced_count"], 2)
            self.assertEqual(rep_fb["dm_skipped_count"], 1)
            info_calls = [args for svc, sub, args in fb_runner.calls if (svc, sub) == ("chat", "+conversation-info")]
            self.assertTrue(all("--group" in args for args in info_calls))
            cm_calls = [args for svc, sub, args in fb_runner.calls if (svc, sub) == ("chat", "+chat-messages")]
            self.assertIn("--page-all", cm_calls[0])
            self.assertIn("--no-reactions", cm_calls[0])
            self.assertEqual(cm_calls[1][cm_calls[1].index("--page-token") + 1], "t1")
            md_fb = next((VaultConfig.load(vdir).sources_root / "groups").rglob("*.md")).read_text(encoding="utf-8")
            self.assertIn("第一页消息", md_fb)
            self.assertIn("第二页消息", md_fb)
            self.assertIn("核验后的真实群", md_fb)

    def test_echoed_cursor_allowlist_fallback_and_routine_sweep_cap(self) -> None:
        echoed_cursor = "x" * 256
        exhausted_payload = {
            "arguments": [],
            "success": True,
            "paging": {
                "hasMore": False,
                "lastCursor": echoed_cursor,
                "pages": 7,
                "requestSatisfied": True,
                "sourceExhausted": True,
                "total": 1,
                "truncated": False,
            },
            "result": {
                "hasMore": False,
                "nextCursor": echoed_cursor,
                "conversationMessagesList": [
                    {
                        "openConversationId": "cid_echo",
                        "singleChat": False,
                        "title": "回显游标群",
                        "messages": [
                            {
                                "messageId": "m_echo_1",
                                "messageType": "text",
                                "createTime": "2026-12-21 15:00:00",
                                "sender": "张三",
                                "text": "已完成分页拉取",
                            }
                        ],
                    }
                ],
            },
        }
        runner = _MockChatRunner(list_all_pages=[exhausted_payload])
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_echo"
            init_vault(vdir, layout="zh", name="回显游标测试")
            rep = sync_dingtalk_chat_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                vault_dir=vdir,
                chat_scope_mode="all_groups",
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep["status"], "SUCCEEDED")
            self.assertTrue(rep["listing_complete"])
            self.assertEqual(rep["synced_count"], 1)
            la_calls = [args for svc, sub, args in runner.calls if (svc, sub) == ("chat", "message")]
            self.assertEqual(len(la_calls), 1)
            con = sqlite3.connect(str(vdir / WAL_DB_FILENAME))
            try:
                hw = con.execute("SELECT high_water_ms FROM cursors WHERE scope_key = 'all_groups'").fetchone()
                self.assertEqual(hw[0], _ms("2026-12-21T15:00:00"))
            finally:
                con.close()

        # Allowlist falls back to per-group +chat-messages when list-all returns truncated/incomplete
        trunc_payload = {
            "success": True,
            "paging": {"hasMore": True, "sourceExhausted": False, "truncated": True},
            "result": {"hasMore": True, "nextCursor": "", "conversationMessagesList": []},
        }
        fb_runner = _MockChatRunner(
            list_all_pages=[trunc_payload],
            conv_info_map={
                "cid_allow_fb": {
                    "success": True,
                    "result": {"conversationInfo": {"openConversationId": "cid_allow_fb", "singleChat": False, "title": "白名单群"}},
                }
            },
            group_messages_map={
                "cid_allow_fb": {
                    "messages": [
                        {
                            "messageId": "m_af_1",
                            "createTime": "2026-12-21 12:00:00",
                            "sender": "李四",
                            "text": "白名单回退成功",
                        }
                    ],
                    "complete": True,
                    "hasMore": False,
                }
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_allow_fb"
            init_vault(vdir, layout="zh", name="白名单回退测试")
            rep_fb = sync_dingtalk_chat_to_vault(
                fb_runner,  # type: ignore[arg-type]
                profile="c1:u1",
                vault_dir=vdir,
                chat_scope_mode="allowlist",
                conversation_ids=("cid_allow_fb",),
                edit_lookback_days=90,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep_fb["status"], "SUCCEEDED")
            self.assertEqual(rep_fb["fetch_mode"], "per_group_fallback")
            self.assertEqual(rep_fb["synced_count"], 1)
            la_args = next(args for svc, sub, args in fb_runner.calls if (svc, sub) == ("chat", "message"))
            start_dt = datetime.fromisoformat(la_args[la_args.index("--start") + 1])
            end_dt = datetime.fromisoformat(la_args[la_args.index("--end") + 1])
            self.assertGreaterEqual((end_dt - start_dt).total_seconds(), 89 * 86400)

            # Routine 24h edit sweep after high_water_ms > 0 caps lookback at 7 days even when edit_lookback_days=90
            con = sqlite3.connect(str(vdir / WAL_DB_FILENAME))
            try:
                con.execute("UPDATE cursors SET last_lookback_at = 0 WHERE scope_key = 'allowlist:cid_allow_fb'")
                con.commit()
            finally:
                con.close()
            routine_runner = _MockChatRunner(list_all_pages=[{**exhausted_payload, "result": {"hasMore": False, "nextCursor": "", "conversationMessagesList": []}}])
            sync_dingtalk_chat_to_vault(
                routine_runner,  # type: ignore[arg-type]
                profile="c1:u1",
                vault_dir=vdir,
                chat_scope_mode="allowlist",
                conversation_ids=("cid_allow_fb",),
                edit_lookback_days=90,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            r_args = next(args for svc, sub, args in routine_runner.calls if (svc, sub) == ("chat", "message"))
            r_start = datetime.fromisoformat(r_args[r_args.index("--start") + 1])
            r_end = datetime.fromisoformat(r_args[r_args.index("--end") + 1])
            self.assertLessEqual((r_end - r_start).total_seconds(), 7 * 86400 + 60)


if __name__ == "__main__":
    unittest.main()
