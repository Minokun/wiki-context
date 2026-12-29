"""Tests for Feishu / Lark Open Platform read-only Wiki & Doc sync and ConsoleState integration."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from wiki_context.config import VaultConfig
from wiki_context.console import ConsoleState
from wiki_context.feishu_sync import (
    FEISHU_SYNC_STATE_FILENAME,
    FeishuClient,
    FeishuSyncError,
    parse_feishu_wiki_token,
    render_docx_blocks_to_markdown,
    sync_feishu_to_vault,
)
from wiki_context.scaffold import init_vault


class _FeishuMockState:
    def __init__(self) -> None:
        self.tenant_token_calls = 0
        self.refresh_calls = 0
        self.rate_limit_once = True
        self.fail_node_token = ""
        self.fail_export = False
        self.docx_fetch_count = 0
        self.valid_refresh = "rt_v1"
        self.spaces = [
            {"space_id": "sp1", "name": "研发知识库", "description": "技术文档"},
        ]
        self.nodes: dict[tuple[str, str], list[dict[str, Any]]] = {
            ("sp1", ""): [
                {
                    "space_id": "sp1",
                    "node_token": "nd_docx",
                    "obj_token": "obj_docx",
                    "obj_type": "docx",
                    "title": "架构说明",
                    "has_child": True,
                    "obj_edit_time": "1700000100",
                },
                {
                    "space_id": "sp1",
                    "node_token": "nd_sheet",
                    "obj_token": "obj_sheet",
                    "obj_type": "sheet",
                    "title": "排期表",
                    "has_child": False,
                    "obj_edit_time": "1700000100",
                },
                {
                    "space_id": "sp1",
                    "node_token": "nd_file_ok",
                    "obj_token": "obj_file_ok",
                    "obj_type": "file",
                    "title": "说明.txt",
                    "has_child": False,
                    "obj_edit_time": "1700000100",
                },
                {
                    "space_id": "sp1",
                    "node_token": "nd_file_zip",
                    "obj_token": "obj_file_zip",
                    "obj_type": "file",
                    "title": "归档.zip",
                    "has_child": False,
                    "obj_edit_time": "1700000100",
                },
                {
                    "space_id": "sp1",
                    "node_token": "nd_mind",
                    "obj_token": "obj_mind",
                    "obj_type": "mindnote",
                    "title": "脑图草稿",
                    "has_child": False,
                    "obj_edit_time": "1700000100",
                },
                # Shortcut cycle pointing back to nd_docx
                {
                    "space_id": "sp1",
                    "node_token": "nd_shortcut_cycle",
                    "origin_node_token": "nd_docx",
                    "obj_token": "obj_docx",
                    "obj_type": "docx",
                    "title": "循环快捷方式",
                    "has_child": True,
                    "obj_edit_time": "1700000100",
                },
            ],
            ("sp1", "nd_docx"): [
                {
                    "space_id": "sp1",
                    "node_token": "nd_child_doc",
                    "obj_token": "obj_child_doc",
                    "obj_type": "doc",
                    "title": "旧版文档",
                    "has_child": False,
                    "obj_edit_time": "1700000200",
                },
            ],
        }
        self.blocks: dict[str, list[dict[str, Any]]] = {
            "obj_docx": [
                {"block_id": "root", "block_type": 1, "children": ["h1", "p1", "tbl1"]},
                {
                    "block_id": "h1",
                    "block_type": 3,
                    "heading1": {"elements": [{"text_run": {"content": "系统总览"}}]},
                },
                {
                    "block_id": "p1",
                    "block_type": 2,
                    "text": {
                        "elements": [
                            {"text_run": {"content": "支持 "}},
                            {"text_run": {"content": "只读同步", "text_element_style": {"bold": True}}},
                        ]
                    },
                },
                {
                    "block_id": "tbl1",
                    "block_type": 31,
                    "table": {"property": {"row_size": 2, "column_size": 2}},
                    "children": ["c00", "c01", "c10", "c11"],
                },
                {"block_id": "c00", "block_type": 32, "children": ["t00"]},
                {"block_id": "c01", "block_type": 32, "children": ["t01"]},
                {"block_id": "c10", "block_type": 32, "children": ["t10"]},
                {"block_id": "c11", "block_type": 32, "children": ["t11"]},
                {"block_id": "t00", "block_type": 2, "text": {"elements": [{"text_run": {"content": "模块"}}]}},
                {"block_id": "t01", "block_type": 2, "text": {"elements": [{"text_run": {"content": "状态"}}]}},
                {"block_id": "t10", "block_type": 2, "text": {"elements": [{"text_run": {"content": "飞书"}}]}},
                {"block_id": "t11", "block_type": 2, "text": {"elements": [{"text_run": {"content": "已就绪"}}]}},
            ],
        }


def _start_feishu_mock(state: _FeishuMockState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, obj: dict[str, Any], code: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")

            if parsed.path == "/open-apis/auth/v3/tenant_access_token/internal":
                state.tenant_token_calls += 1
                if body.get("app_id") == "cli_test" and body.get("app_secret") == "sec_test":
                    self._send_json({"code": 0, "tenant_access_token": "t-ok", "expire": 7200})
                else:
                    self._send_json({"code": 10003, "msg": "invalid app"}, code=401)
                return

            if parsed.path == "/open-apis/authen/v2/oauth/token":
                gt = body.get("grant_type")
                if gt == "authorization_code" and body.get("code") == "good_code":
                    self._send_json(
                        {
                            "code": 0,
                            "access_token": "u-at-1",
                            "refresh_token": "rt_v1",
                            "expires_in": 7200,
                        }
                    )
                    return
                if gt == "refresh_token":
                    state.refresh_calls += 1
                    if body.get("refresh_token") == state.valid_refresh:
                        state.valid_refresh = f"rt_v{state.refresh_calls + 1}"
                        self._send_json(
                            {
                                "code": 0,
                                "access_token": f"u-at-{state.refresh_calls + 1}",
                                "refresh_token": state.valid_refresh,
                                "expires_in": 7200,
                            }
                        )
                    else:
                        self._send_json({"code": 20026, "msg": "refresh token reused"}, code=401)
                    return
                self._send_json({"code": 20003, "msg": "bad code"}, code=401)
                return

            if parsed.path == "/open-apis/drive/v1/export_tasks":
                if state.fail_export:
                    self._send_json({"code": 131006, "msg": "no export perm"}, code=403)
                else:
                    self._send_json({"code": 0, "data": {"ticket": "tkt_1"}})
                return

            self._send_json({"code": 404, "msg": "not found"}, code=404)

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            p = parsed.path

            if p == "/open-apis/authen/v1/user_info":
                self._send_json({"code": 0, "data": {"name": "王五", "open_id": "ou_123"}})
                return

            if p == "/open-apis/wiki/v2/spaces":
                if state.rate_limit_once:
                    state.rate_limit_once = False
                    self._send_json({"code": 99991400, "msg": "rate limit"}, code=429)
                    return
                self._send_json({"code": 0, "data": {"items": state.spaces, "has_more": False}})
                return

            if p == "/open-apis/wiki/v2/spaces/sp1/nodes":
                parent = (qs.get("parent_node_token") or [""])[0]
                if parent == state.fail_node_token and state.fail_node_token:
                    self._send_json({"code": 131006, "msg": "denied"}, code=403)
                    return
                items = state.nodes.get(("sp1", parent), [])
                self._send_json({"code": 0, "data": {"items": items, "has_more": False}})
                return

            if p == "/open-apis/wiki/v2/spaces/get_node":
                tok = (qs.get("token") or [""])[0]
                for row_list in state.nodes.values():
                    for item in row_list:
                        if item["node_token"] == tok:
                            self._send_json({"code": 0, "data": {"node": item}})
                            return
                self._send_json({"code": 131005, "msg": "not found"}, code=404)
                return

            if p == "/open-apis/docx/v1/documents/obj_docx/blocks":
                state.docx_fetch_count += 1
                self._send_json({"code": 0, "data": {"items": state.blocks["obj_docx"], "has_more": False}})
                return

            if p == "/open-apis/doc/v2/obj_child_doc/raw_content":
                self._send_json({"code": 0, "data": {"content": "旧版文档正文内容"}})
                return

            if p == "/open-apis/drive/v1/export_tasks/tkt_1":
                self._send_json({"code": 0, "data": {"result": {"job_status": 0, "file_token": "exp_f1"}}})
                return

            if p == "/open-apis/drive/v1/export_tasks/file/exp_f1/download":
                data = b"PK\x03\x04fake-xlsx"
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if p == "/open-apis/drive/v1/files/obj_file_ok/download":
                data = "附件文本内容\n".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            self._send_json({"code": 404, "msg": f"unknown {p}"}, code=404)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


class TestFeishuSync(unittest.TestCase):
    def test_parse_wiki_token_and_blocks_to_markdown(self):
        assert parse_feishu_wiki_token("https://demo.feishu.cn/wiki/AbCdEf123456?from=from_copylink") == "AbCdEf123456"
        assert parse_feishu_wiki_token("https://demo.larksuite.com/docx/DocTok987654") == "DocTok987654"
        assert parse_feishu_wiki_token("RawToken_12345") == "RawToken_12345"
        with self.assertRaises(FeishuSyncError):
            parse_feishu_wiki_token("bad!")

        blocks = [
            {"block_id": "r", "block_type": 1, "children": ["h", "b", "c", "t", "q", "hr", "tbl"]},
            {"block_id": "h", "block_type": 4, "heading2": {"elements": [{"text_run": {"content": "标题"}}]}},
            {"block_id": "b", "block_type": 12, "bullet": {"elements": [{"text_run": {"content": "条目"}}]}},
            {
                "block_id": "c",
                "block_type": 14,
                "code": {"style": {"language": 56}, "elements": [{"text_run": {"content": "print(1)"}}]},
            },
            {
                "block_id": "t",
                "block_type": 17,
                "todo": {"style": {"done": True}, "elements": [{"text_run": {"content": "已完成"}}]},
            },
            {"block_id": "q", "block_type": 15, "quote": {"elements": [{"text_run": {"content": "引用"}}]}},
            {"block_id": "hr", "block_type": 22},
            {
                "block_id": "tbl",
                "block_type": 31,
                "table": {"property": {"row_size": 2, "column_size": 2}},
                "children": ["c1", "c2", "c3", "c4"],
            },
            {"block_id": "c1", "block_type": 32, "children": ["p1"]},
            {"block_id": "c2", "block_type": 32, "children": ["p2"]},
            {"block_id": "c3", "block_type": 32, "children": ["p3"]},
            {"block_id": "c4", "block_type": 32, "children": ["p4"]},
            {"block_id": "p1", "block_type": 2, "text": {"elements": [{"text_run": {"content": "A|B"}}]}},
            {"block_id": "p2", "block_type": 2, "text": {"elements": [{"text_run": {"content": "列2"}}]}},
            {"block_id": "p3", "block_type": 2, "text": {"elements": [{"text_run": {"content": "v1"}}]}},
            {"block_id": "p4", "block_type": 2, "text": {"elements": [{"text_run": {"content": "v2"}}]}},
        ]
        md = render_docx_blocks_to_markdown(blocks, title="测试文档")
        assert "# 测试文档" in md
        assert "## 标题" in md
        assert "- 条目" in md
        assert "```python\nprint(1)\n```" in md
        assert "- [x] 已完成" in md
        assert "> 引用" in md
        assert "---" in md
        assert "| A\\|B | 列2 |" in md

    def test_feishu_sync_rate_limit_export_incremental_stub_and_deletion_guard(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            st = _FeishuMockState()
            srv, base = _start_feishu_mock(st)
            try:
                cli = FeishuClient(
                    "cli_test",
                    "sec_test",
                    api_base_override=base,
                    request_interval=0.0,
                )
                # First call hits 429/99991400 then retries cleanly
                probe = cli.test_connection()
                assert probe["ok"] is True
                assert probe["space_count"] == 1
                assert st.tenant_token_calls == 1

                vdir = tmp_path / "fs_vault"
                init_vault(vdir, layout="zh", name="研发知识库")
                r1 = sync_feishu_to_vault(
                    cli,
                    connection_id="fs-1",
                    space_id="sp1",
                    vault_name="研发知识库",
                    vault_dir=vdir,
                )
                assert r1["complete"] is True
                assert r1["skipped_non_doc"] == 1  # zip skipped
                assert r1["stub_count"] == 1  # mindnote stubbed
                assert r1["error_count"] == 0
                cfg = VaultConfig.load(vdir)
                docx_md = (cfg.sources_root / "架构说明.md").read_text(encoding="utf-8")
                assert "**只读同步**" in docx_md
                assert "| 模块 | 状态 |" in docx_md
                assert (cfg.sources_root / "架构说明" / "旧版文档.md").is_file()
                assert (cfg.sources_root / "排期表.xlsx").is_file()
                assert (cfg.sources_root / "说明.txt").is_file()
                assert not (cfg.sources_root / "归档.zip").exists()
                assert "sec_test" not in (vdir / FEISHU_SYNC_STATE_FILENAME).read_text(encoding="utf-8")

                # 2nd incremental run: skips unchanged docx/doc/sheet/file (only stub refreshes)
                prev_docx_hits = st.docx_fetch_count
                r2 = sync_feishu_to_vault(
                    cli,
                    connection_id="fs-1",
                    space_id="sp1",
                    vault_name="研发知识库",
                    vault_dir=vdir,
                )
                assert st.docx_fetch_count == prev_docx_hits
                assert r2["unchanged"] == 4  # docx + child doc + sheet + txt

                # Export failure gracefully degrades sheet to stub .md without breaking sync
                st.fail_export = True
                r_stub = sync_feishu_to_vault(
                    cli,
                    connection_id="fs-1",
                    space_id="sp1",
                    vault_name="研发知识库",
                    vault_dir=vdir,
                    force=True,
                )
                assert r_stub["complete"] is True
                assert r_stub["stub_count"] == 2  # mindnote + sheet fallback stub
                assert (cfg.sources_root / "排期表.md").is_file()

                # Partial error MUST NOT delete stale mirrors
                st.nodes[("sp1", "")] = [n for n in st.nodes[("sp1", "")] if n["node_token"] != "nd_file_ok"]
                st.fail_node_token = "nd_docx"
                r_err = sync_feishu_to_vault(
                    cli,
                    connection_id="fs-1",
                    space_id="sp1",
                    vault_name="研发知识库",
                    vault_dir=vdir,
                )
                assert r_err["complete"] is False
                assert r_err["removed"] == 0
                assert (cfg.sources_root / "说明.txt").is_file()
            finally:
                srv.shutdown()

    def test_console_feishu_multi_app_oauth_rotation_and_replay_guard(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            st = _FeishuMockState()
            srv, base = _start_feishu_mock(st)
            try:
                def factory(app_id, app_secret, **kw):
                    return FeishuClient(app_id, app_secret, api_base_override=base, request_interval=0.0, **kw)

                cs = ConsoleState(config_dir=tmp_path / "cfg", client_home=tmp_path / "home", enable_watcher=False)
                try:
                    res_save = cs.save_feishu_connection(
                        name="研发飞书",
                        domain="feishu",
                        app_id="cli_test",
                        app_secret="sec_test",
                        client_factory=factory,
                    )
                    cid = res_save["connection_id"]
                    if os.name != "nt":
                        assert stat.S_IMODE(os.stat(tmp_path / "cfg" / "feishu_connections.json").st_mode) == 0o600

                    # Public status masks secrets
                    pub = cs.get_feishu_status(redirect_uri="http://127.0.0.1:8765/api/integrations/feishu/oauth/callback")
                    assert "sec_test" not in json.dumps(pub)
                    assert pub["connections"][0]["app_id_masked"]

                    # Start OAuth and complete once -> replay MUST fail
                    oauth = cs.start_feishu_oauth(
                        connection_id=cid,
                        redirect_uri="http://127.0.0.1:8765/api/integrations/feishu/oauth/callback",
                        client_factory=factory,
                    )
                    cb = cs.complete_feishu_oauth(oauth["state"], "good_code", client_factory=factory)
                    assert cb["user_name"] == "王五"
                    with self.assertRaisesRegex(FeishuSyncError, "已失效或已被使用"):
                        cs.complete_feishu_oauth(oauth["state"], "good_code", client_factory=factory)

                    # Single-use refresh token rotation under lock persists rotated token immediately
                    conn_before = cs._get_feishu_connection(cid)
                    assert conn_before["refresh_token"] == "rt_v1"
                    cli_rot = cs._make_feishu_client(cid, client_factory=factory)
                    new_tok = cli_rot._get_user_token(force_refresh=True)
                    assert new_tok == "u-at-2"
                    conn_after = cs._get_feishu_connection(cid)
                    assert conn_after["refresh_token"] == "rt_v2"
                    assert "rt_v2" not in json.dumps(cs.get_feishu_status())

                    # Connect space + sync + read-only guard + delete guard
                    conn_v = cs.connect_feishu_space(
                        connection_id=cid,
                        space_id="sp1",
                        vault_name="研发知识库",
                        sync_now=True,
                        async_sync=False,
                        client_factory=factory,
                    )
                    vid = conn_v["vault_id"]
                    with self.assertRaisesRegex(ValueError, "仍绑定知识库"):
                        cs.delete_feishu_connection(cid)
                    with self.assertRaises(ValueError):
                        cs.import_vault_content(vault_id=vid, content="<p>x</p>", title="t")

                    ov = cs.list_vaults_detailed()
                    entry = next(v for v in ov if v["id"] == vid)
                    assert entry["source_type"] == "feishu"
                    assert entry["feishu_last_synced_at"]
                    assert entry["feishu_stub_count"] == 1
                finally:
                    cs.close()
            finally:
                srv.shutdown()


def _start_feishu_qr_mock():
    st: dict[str, Any] = {
        "reg_polls": 0,
        "dev_polls": 0,
        "deny_mode": False,
        "slow_once": True,
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, obj: dict[str, Any], code: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length).decode("utf-8")
            form = urllib.parse.parse_qs(body)
            if self.path == "/oauth/v1/app/registration":
                action = (form.get("action") or [""])[0]
                if action == "begin":
                    self._send_json(
                        {
                            "device_code": "reg_dc_1",
                            "user_code": "ABCD-1234",
                            "verification_uri": "https://open.feishu.cn/page/launcher",
                            "verification_uri_complete": "https://open.feishu.cn/page/launcher?user_code=ABCD-1234",
                            "expire_in": 300,
                            "interval": 1,
                        }
                    )
                    return
                if action == "poll":
                    st["reg_polls"] += 1
                    if st["deny_mode"]:
                        self._send_json({"error": "access_denied", "error_description": "用户拒绝"})
                        return
                    if st["reg_polls"] == 1:
                        self._send_json({"error": "authorization_pending"})
                        return
                    self._send_json(
                        {
                            "code": 0,
                            "client_id": "cli_qr_app",
                            "client_secret": "sec_qr_secret",
                            "user_info": {"open_id": "ou_qr", "tenant_brand": "feishu"},
                        }
                    )
                    return

            if self.path == "/oauth/v1/device_authorization":
                self._send_json(
                    {
                        "device_code": "dev_dc_2",
                        "user_code": "WXYZ-5678",
                        "verification_uri": "https://accounts.feishu.cn/device",
                        "verification_uri_complete": "https://accounts.feishu.cn/device?user_code=WXYZ-5678",
                        "expires_in": 240,
                        "interval": 1,
                    }
                )
                return

            if self.path == "/oauth/v3/token":
                st["dev_polls"] += 1
                if st["deny_mode"]:
                    self._send_json({"error": "access_denied", "error_description": "用户取消"}, code=400)
                    return
                if st["slow_once"]:
                    st["slow_once"] = False
                    self._send_json({"error": "slow_down"}, code=400)
                    return
                if st["dev_polls"] < 3:
                    self._send_json({"error": "authorization_pending"}, code=400)
                    return
                self._send_json(
                    {
                        "access_token": "u_qr_at",
                        "refresh_token": "u_qr_rt",
                        "expires_in": 7200,
                        "scope": "wiki:wiki:readonly offline_access",
                    }
                )
                return

            self._send_json({"error": "not_found"}, code=404)

        def do_GET(self):
            if self.path == "/open-apis/authen/v1/user_info":
                self._send_json({"code": 0, "data": {"name": "赵六", "open_id": "ou_qr"}})
                return
            self._send_json({"code": 404}, code=404)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_port}", st


class TestFeishuQrLogin(unittest.TestCase):
    def test_feishu_qr_login_full_flow_user_only_cancel_and_denied(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            srv, base, st = _start_feishu_qr_mock()
            try:
                cs = ConsoleState(config_dir=tmp_path / "cfg", client_home=tmp_path / "home", enable_watcher=False)
                try:
                    # 1. Full 2-step QR flow (app registration -> device auth -> succeeded)
                    snap0 = cs.start_feishu_qr_login(
                        domain="feishu",
                        accounts_base_override=base,
                        api_base_override=base,
                        poll_interval_override=0.05,
                    )
                    assert snap0["mode"] == "full"
                    assert snap0["state"] == "awaiting_app_scan"
                    assert snap0["step"] == 1
                    assert snap0["total_steps"] == 2
                    assert snap0["qr_svg_data_uri"].startswith("data:image/svg+xml;base64,")
                    assert "reg_dc_1" not in json.dumps(snap0)

                    deadline = time.monotonic() + 12.0
                    final = snap0
                    saw_step2 = False
                    while time.monotonic() < deadline:
                        cur = cs.get_feishu_qr_login_status(snap0["session_id"])
                        if cur["state"] == "awaiting_user_scan" and cur["step"] == 2:
                            saw_step2 = True
                            assert cur["qr_svg_data_uri"].startswith("data:image/svg+xml;base64,")
                            assert "dev_dc_2" not in json.dumps(cur)
                            assert "sec_qr_secret" not in json.dumps(cur)
                        if cur["state"] == "succeeded":
                            final = cur
                            break
                        time.sleep(0.05)

                    assert saw_step2 is True
                    assert final["state"] == "succeeded"
                    assert final["user_name"] == "赵六"
                    assert "u_qr_at" not in json.dumps(final)
                    assert "u_qr_rt" not in json.dumps(final)
                    assert "sec_qr_secret" not in json.dumps(final)
                    if os.name != "nt":
                        assert stat.S_IMODE(os.stat(tmp_path / "cfg" / "feishu_connections.json").st_mode) == 0o600
                    cid = final["connection_id"]
                    assert cid
                    assert final["status"]["connections"][0]["has_user_auth"] is True
                    assert final["status"]["connections"][0]["user_name"] == "赵六"

                    # 2. Existing app 1-step user_only QR flow + cancel
                    st["dev_polls"] = 0
                    st["slow_once"] = False
                    u_snap = cs.start_feishu_qr_login(
                        connection_id=cid,
                        accounts_base_override=base,
                        api_base_override=base,
                        poll_interval_override=0.2,
                    )
                    assert u_snap["mode"] == "user_only"
                    assert u_snap["step"] == 1
                    assert u_snap["total_steps"] == 1
                    assert cs.cancel_feishu_qr_login(u_snap["session_id"])["cancelled"] == 1
                    assert cs.get_feishu_qr_login_status(u_snap["session_id"])["state"] == "cancelled"

                    # 3. Denied outcome maps cleanly to failed
                    st["deny_mode"] = True
                    d_snap = cs.start_feishu_qr_login(
                        domain="feishu",
                        accounts_base_override=base,
                        api_base_override=base,
                        poll_interval_override=0.05,
                    )
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        cur = cs.get_feishu_qr_login_status(d_snap["session_id"])
                        if cur["state"] == "failed":
                            assert "用户拒绝" in cur["error"]
                            break
                        time.sleep(0.05)
                    else:
                        self.fail("expected denied QR session to reach failed state")
                finally:
                    cs.close()
            finally:
                srv.shutdown()
