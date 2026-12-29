from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from wiki_context.config import VaultConfig
from wiki_context.console import ConsoleState
from wiki_context.ima_sync import ImaClient, ImaOpenApiError, sync_ima_kb_to_vault
from wiki_context.scaffold import init_vault


class _FakeImaClient(ImaClient):
    """In-memory stub of ImaClient simulating folders, notes, files, and incremental updates."""

    def __init__(self, *, client_id: str = "sample-cid-1001", api_key: str = "sample-val-2002") -> None:
        super().__init__(client_id, api_key)
        self.kbs: list[dict[str, Any]] = [
            {
                "kb_id": "kb_001",
                "name": "微信收藏与技术笔记",
                "description": "个人微信文章与 PDF",
                "knowledge_count": 3,
                "is_shared": False,
            }
        ]
        self.folders: dict[str, list[dict[str, Any]]] = {
            "": [
                {
                    "media_id": "folder_sub",
                    "media_type": 99,
                    "title": "AI 论文",
                    "update_time": "2026-12-01T00:00:00Z",
                },
                {
                    "media_id": "note_01",
                    "media_type": 11,
                    "title": "大模型推理优化笔记",
                    "update_time": "2026-12-01T10:00:00Z",
                    "notebook_ext_info": {"notebook_id": "nb_doc_01"},
                },
            ],
            "folder_sub": [
                {
                    "media_id": "folder_sub",
                    "media_type": 99,
                    "title": "self-loop",
                },
                {
                    "media_id": "file_01",
                    "media_type": 2,
                    "title": "KV缓存架构说明.txt",
                    "update_time": "2026-12-01T11:00:00Z",
                },
            ],
        }
        self.note_bodies: dict[str, str] = {
            "nb_doc_01": "# 大模型推理优化\n\n使用 PagedAttention 与量化可显著降低显存占用。",
        }
        self.file_bytes: dict[str, tuple[bytes, str]] = {
            "file_01": ("KV Cache 压缩与分组查询注意力 GQA 实战总结。".encode("utf-8"), "text/plain"),
        }
        self.note_fetches: list[str] = []
        self.file_downloads: list[str] = []

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        clean = path.lstrip("/")
        if clean == "wiki/v1/get_addable_knowledge_base_list":
            return {
                "info_list": [
                    {
                        "id": kb["kb_id"],
                        "name": kb["name"],
                        "description": kb["description"],
                        "knowledge_count": kb["knowledge_count"],
                        "is_shared": kb["is_shared"],
                    }
                    for kb in self.kbs
                ],
                "is_end": True,
            }
        if clean == "wiki/v1/search_knowledge_base":
            return {"info_list": [], "is_end": True}
        if clean == "wiki/v1/get_knowledge_list":
            folder_id = str(payload.get("folder_id") or "")
            return {
                "knowledge_list": list(self.folders.get(folder_id, [])),
                "is_end": True,
            }
        if clean == "note/v1/get_doc_content":
            nid = str(payload.get("note_id") or "")
            self.note_fetches.append(nid)
            return {"content": self.note_bodies.get(nid, "")}
        if clean == "wiki/v1/get_media_info":
            mid = str(payload.get("media_id") or "")
            return {
                "url_info": {
                    "url": f"https://example.invalid/mock/{mid}",
                    "headers": {"X-IMA-Sign": "ok"},
                }
            }
        raise AssertionError(f"Unexpected ima API path: {path}")

    def download_signed_url(
        self,
        url: str,
        *,
        extra_headers: dict[str, str] | None = None,
        max_bytes: int = 128 * 1024 * 1024,
    ) -> tuple[bytes, str]:
        mid = url.rsplit("/", 1)[-1]
        self.file_downloads.append(mid)
        return self.file_bytes[mid]


class TestImaSync(unittest.TestCase):
    def test_recursive_incremental_and_delete_sync(self) -> None:
        client = _FakeImaClient()
        with tempfile.TemporaryDirectory() as td:
            vdir = Path(td) / "ima_vault"
            init_vault(vdir, layout="zh", name="微信收藏与技术笔记")
            cfg = VaultConfig.load(vdir)
            sources_dir = cfg.sources_root

            res1 = sync_ima_kb_to_vault(
                client=client,
                kb_id="kb_001",
                kb_name="微信收藏与技术笔记",
                vault_dir=vdir,
            )
            self.assertEqual(res1["total_remote"], 2)
            self.assertEqual(res1["synced"], 2)
            self.assertEqual(res1["unchanged"], 0)
            self.assertEqual(res1["removed"], 0)
            self.assertEqual(len(res1["errors"]), 0)
            self.assertEqual(client.note_fetches, ["nb_doc_01"])
            self.assertEqual(client.file_downloads, ["file_01"])

            note_files = list(sources_dir.glob("*.md"))
            self.assertEqual(len(note_files), 1)
            note_text = note_files[0].read_text(encoding="utf-8")
            self.assertIn("PagedAttention", note_text)
            self.assertIn('ima_id: "note_01"', note_text)

            nested_txt = list((sources_dir / "AI 论文").glob("*.txt"))
            self.assertEqual(len(nested_txt), 1)
            self.assertIn("GQA", nested_txt[0].read_text(encoding="utf-8"))

            client.note_fetches.clear()
            client.file_downloads.clear()
            res2 = sync_ima_kb_to_vault(
                client=client,
                kb_id="kb_001",
                kb_name="微信收藏与技术笔记",
                vault_dir=vdir,
            )
            self.assertEqual(res2["synced"], 0)
            self.assertEqual(res2["unchanged"], 2)
            self.assertEqual(client.note_fetches, [])
            self.assertEqual(client.file_downloads, [])

            client.folders["folder_sub"] = []
            res3 = sync_ima_kb_to_vault(
                client=client,
                kb_id="kb_001",
                kb_name="微信收藏与技术笔记",
                vault_dir=vdir,
            )
            self.assertEqual(res3["removed"], 1)
            self.assertFalse(nested_txt[0].exists())

    def test_console_ima_credentials_connect_and_search(self) -> None:
        fake_client = _FakeImaClient()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = ConsoleState(config_dir=root / "cfg")
            try:
                with patch("wiki_context.console.ImaClient", return_value=fake_client):
                    saved = state.save_ima_credentials("sample-cid-1001", "sample-val-2002", verify=True)
                    self.assertTrue(saved["has_credentials"])
                    self.assertIn("****", saved["api_key_masked"])

                    cred_path = root / "cfg" / "ima_credentials.json"
                    self.assertTrue(cred_path.exists())
                    if os.name != "nt":
                        mode = stat.S_IMODE(os.stat(cred_path).st_mode)
                        self.assertEqual(mode, 0o600)

                    kbs_res = state.list_ima_kbs()
                    kbs = kbs_res["kbs"]
                    self.assertEqual(len(kbs), 1)
                    self.assertEqual(kbs[0]["kb_id"], "kb_001")
                    self.assertEqual(kbs[0]["connected_vault_id"], "")

                    conn = state.connect_ima_kb(kb_id="kb_001", kb_name="微信收藏与技术笔记", sync_now=True, async_sync=False)
                    vid = conn["vault_id"]
                    self.assertIn("ima", vid)
                    self.assertEqual(conn["sync_result"]["synced"], 2)

                    kbs_after = state.list_ima_kbs()["kbs"]
                    self.assertEqual(kbs_after[0]["connected_vault_id"], vid)

                    detailed = state.list_vaults_detailed()
                    matched = [v for v in detailed if v["id"] == vid]
                    self.assertEqual(len(matched), 1)
                    self.assertEqual(matched[0]["source_type"], "ima")
                    self.assertEqual(matched[0]["ima_kb_id"], "kb_001")
                    self.assertGreaterEqual(matched[0]["docs"], 2)

                    cleared = state.clear_ima_credentials()
                    self.assertFalse(cleared["has_credentials"])
                    self.assertFalse(cred_path.exists())
            finally:
                state.close()

    def test_update_time_zero_folder_move_and_watcher_isolation(self) -> None:
        client = _FakeImaClient()
        # Give note_01 update_time="0" to ensure it is NOT falsely skipped on future updates
        client.folders[""][1]["update_time"] = "0"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vdir = root / "ima_v"
            init_vault(vdir, layout="zh", name="测试ima")
            with patch("wiki_context.ima_sync.sync_vault", return_value={"converted": 0}) as m_sync:
                sync_ima_kb_to_vault(
                    client=client,
                    kb_id="kb_001",
                    kb_name="测试ima",
                    vault_dir=vdir,
                    force=True,
                    config_dir=root / "cfg",
                )
                self.assertEqual(m_sync.call_count, 1)
                self.assertEqual(m_sync.call_args.kwargs.get("force"), True)
                self.assertEqual(m_sync.call_args.kwargs.get("config_dir"), root / "cfg")

            # Change body of note_01 while keeping update_time="0": must re-fetch
            client.note_fetches.clear()
            client.note_bodies["nb_doc_01"] = "# 新内容\n\n更新后的正文。"
            res_u0 = sync_ima_kb_to_vault(
                client=client,
                kb_id="kb_001",
                kb_name="测试ima",
                vault_dir=vdir,
            )
            self.assertIn("nb_doc_01", client.note_fetches)
            self.assertEqual(res_u0["synced"], 1)

            # Move file_01 from folder_sub back to root with same update_time -> must move local file
            moved_item = dict(client.folders["folder_sub"][1])
            client.folders["folder_sub"] = [client.folders["folder_sub"][0]]
            client.folders[""].append(moved_item)
            sync_ima_kb_to_vault(client=client, kb_id="kb_001", kb_name="测试ima", vault_dir=vdir)
            cfg = VaultConfig.load(vdir)
            self.assertTrue((cfg.sources_root / "KV缓存架构说明.txt").is_file())
            self.assertFalse((cfg.sources_root / "AI 论文" / "KV缓存架构说明.txt").exists())

            # Console watcher trigger must NOT hit remote ima API
            state = ConsoleState(config_dir=root / "cfg2")
            try:
                with patch("wiki_context.console.ImaClient", return_value=client):
                    state.save_ima_credentials("sample-cid-1001", "sample-val-2002", verify=True)
                    conn = state.connect_ima_kb(kb_id="kb_001", kb_name="测试ima", sync_now=False, async_sync=False)
                asst_cfg = state.get_assistant_config()
                self.assertTrue(asst_cfg["vaults"][conn["vault_id"]]["enabled"])
                with patch("wiki_context.console.sync_ima_kb_to_vault") as m_ima:
                    state.sync_registered_vault(conn["vault_id"], trigger="watcher")
                    m_ima.assert_not_called()
            finally:
                state.close()

    def test_stub_items_marked_with_sync_quality_and_persisted(self) -> None:
        client = _FakeImaClient()
        # Add 22 items with neither resolved_note_id nor dl_url so stub_items caps at 20 while stub_count == 22
        stub_entries = [
            {
                "media_id": f"stub_{i:02d}",
                "media_type": 2,
                "title": f"仅摘要条目-{i:02d}.pdf",
                "update_time": f"2026-12-02T00:{i:02d}:00Z",
                "abstract": f"摘要内容 {i:02d}",
            }
            for i in range(22)
        ]
        client.folders["folder_sub"].extend(stub_entries)

        orig_post = client._post

        def _post_with_empty_media_info(path: str, payload: dict[str, Any]) -> dict[str, Any]:
            if path.lstrip("/") == "wiki/v1/get_media_info" and str(payload.get("media_id") or "").startswith("stub_"):
                return {}
            return orig_post(path, payload)

        with patch.object(client, "_post", side_effect=_post_with_empty_media_info):
            with tempfile.TemporaryDirectory() as td:
                vdir = Path(td) / "ima_stub_v"
                init_vault(vdir, layout="zh", name="存根测试")
                res1 = sync_ima_kb_to_vault(
                    client=client,
                    kb_id="kb_001",
                    kb_name="存根测试",
                    vault_dir=vdir,
                )
                self.assertEqual(res1["stub_count"], 22)
                self.assertEqual(len(res1["stub_items"]), 20)
                self.assertEqual(res1["stub_items"][0]["media_id"], "stub_00")

                cfg = VaultConfig.load(vdir)
                stub_md = (cfg.sources_root / res1["stub_items"][0]["rel_path"]).read_text(encoding="utf-8")
                self.assertIn('sync_quality: "stub_only"', stub_md)
                self.assertIn("摘要内容 00", stub_md)

                import json as _json

                state_doc = _json.loads((vdir / ".ima_sync_state.json").read_text(encoding="utf-8"))
                self.assertTrue(state_doc["items"]["stub_00"].get("is_stub"))
                self.assertNotIn("is_stub", state_doc["items"]["note_01"])

                # Subsequent incremental sync still reports persisted stubs
                res2 = sync_ima_kb_to_vault(
                    client=client,
                    kb_id="kb_001",
                    kb_name="存根测试",
                    vault_dir=vdir,
                )
                self.assertEqual(res2["synced"], 0)
                self.assertEqual(res2["stub_count"], 22)
                self.assertEqual(len(res2["stub_items"]), 20)

    def test_official_limits_addable_key_empty_kb_and_folder_info(self) -> None:
        client = _FakeImaClient()
        seen_limits: dict[str, int] = {}

        def _official_post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
            clean = path.lstrip("/")
            if clean == "wiki/v1/get_addable_knowledge_base_list":
                seen_limits[clean] = int(payload.get("limit", 0))
                return {
                    "addable_knowledge_base_list": [{"id": "kb_add_1", "name": "我的知识库"}],
                    "is_end": True,
                }
            if clean == "wiki/v1/search_knowledge_base":
                lim = int(payload.get("limit", 0))
                seen_limits[clean] = lim
                if lim > 20 or lim <= 0:
                    raise ImaOpenApiError(
                        "ima OpenAPI 返回错误（code=51）：invalid SearchKnowledgeBaseReq.Limit: value must be inside range (0, 20]",
                        status_code=200,
                        api_code=51,
                    )
                return {"info_list": [{"id": "kb_shared_1", "name": "共享库"}], "is_end": True}
            raise AssertionError(f"Unexpected path: {clean}")

        with patch.object(client, "_post", side_effect=_official_post):
            probe = client.test_connection()
            self.assertTrue(probe["ok"])
            self.assertEqual(probe["kb_count"], 2)
            self.assertEqual(seen_limits["wiki/v1/get_addable_knowledge_base_list"], 50)
            self.assertEqual(seen_limits["wiki/v1/search_knowledge_base"], 20)
            self.assertEqual({k["kb_id"] for k in probe["kbs"]}, {"kb_add_1", "kb_shared_1"})

        # Valid account with 0 KBs: primary succeeds with empty list, secondary errors -> must NOT fail
        def _empty_account_post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
            clean = path.lstrip("/")
            if clean == "wiki/v1/get_addable_knowledge_base_list":
                return {"addable_knowledge_base_list": [], "is_end": True}
            if clean == "wiki/v1/search_knowledge_base":
                raise ImaOpenApiError("ima OpenAPI 返回错误（code=500）：search unavailable", api_code=500)
            raise AssertionError(f"Unexpected path: {clean}")

        with patch.object(client, "_post", side_effect=_empty_account_post):
            probe_empty = client.test_connection()
            self.assertTrue(probe_empty["ok"])
            self.assertEqual(probe_empty["kb_count"], 0)
            self.assertEqual(probe_empty["kbs"], [])

        # Official FolderInfo shape (folder_id + name without media_type=99 / media_id)
        # and KnowledgeInfo omitting media_type until get_media_info returns media_type=11
        def _official_folder_post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
            clean = path.lstrip("/")
            if clean == "wiki/v1/get_knowledge_list":
                fid = str(payload.get("folder_id") or "")
                if not fid:
                    return {
                        "knowledge_list": [
                            {"folder_id": "f_official", "name": "官方目录", "file_number": 1},
                        ],
                        "is_end": True,
                    }
                if fid == "f_official":
                    return {
                        "knowledge_list": [
                            {"media_id": "m_note_official", "title": "官方目录里的笔记"},
                        ],
                        "is_end": True,
                    }
                return {"knowledge_list": [], "is_end": True}
            if clean == "wiki/v1/get_media_info":
                return {"media_type": 11, "notebook_ext_info": {"notebook_id": "nb_official_1"}}
            if clean == "note/v1/get_doc_content":
                return {"content": "官方格式笔记正文内容"}
            raise AssertionError(f"Unexpected path: {clean}")

        with patch.object(client, "_post", side_effect=_official_folder_post):
            with tempfile.TemporaryDirectory() as td:
                vdir = Path(td) / "ima_official"
                init_vault(vdir, layout="zh", name="官方测试")
                res = sync_ima_kb_to_vault(
                    client=client,
                    kb_id="kb_add_1",
                    kb_name="官方测试",
                    vault_dir=vdir,
                )
                self.assertEqual(res["total_remote"], 1)
                self.assertEqual(res["synced"], 1)
                cfg = VaultConfig.load(vdir)
                md_path = cfg.sources_root / "官方目录" / "官方目录里的笔记.md"
                self.assertTrue(md_path.is_file())
                md_text = md_path.read_text(encoding="utf-8")
                self.assertIn("ima_media_type: 11", md_text)
                self.assertIn("官方格式笔记正文内容", md_text)

    def test_unindexed_ima_vault_does_not_crash_listing(self) -> None:
        fake_client = _FakeImaClient()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = ConsoleState(config_dir=root / "cfg")
            try:
                with patch("wiki_context.console.ImaClient", return_value=fake_client):
                    state.save_ima_credentials("sample-cid-1001", "sample-val-2002", verify=True)
                    conn = state.connect_ima_kb(
                        kb_id="kb_001",
                        kb_name="未索引测试库",
                        sync_now=False,
                        async_sync=False,
                    )
                vid = conn["vault_id"]
                vpath = Path(conn["path"])

                # Freshly initialized vault with no index yet must list cleanly as ready=False, docs=0
                listed = [v for v in state.list_vaults_detailed() if v["id"] == vid]
                self.assertEqual(len(listed), 1)
                self.assertFalse(listed[0]["ready"])
                self.assertEqual(listed[0]["docs"], 0)

                # Even if registered in gateway before index exists, list_vaults_detailed must not raise
                state.gateway.upsert_vault(vid, vpath)
                listed_after_upsert = [v for v in state.list_vaults_detailed() if v["id"] == vid]
                self.assertEqual(len(listed_after_upsert), 1)
                self.assertFalse(listed_after_upsert[0]["ready"])
                self.assertEqual(listed_after_upsert[0]["docs"], 0)
            finally:
                state.close()

    def test_rate_limit_retry_anti_bot_perm_fastfail_and_compiler_skip_stubs(self) -> None:
        import io
        import json as _json
        from wiki_context.compiler import plan_compilation
        from wiki_context.sync import sync_vault

        # 1. ImaClient._post retries code=20002 and succeeds on later attempt
        cli = ImaClient("sample-cid", "sample-key", request_interval=0.0, max_retries=3, retry_base_delay=0.0)
        attempts = {"n": 0}

        class _MockResp:
            def __init__(self, body: bytes, status: int = 200) -> None:
                self._bio = io.BytesIO(body)
                self.status = status
                self.headers: dict[str, str] = {}

            def read(self, n: int = -1) -> bytes:
                return self._bio.read(n)

            def __enter__(self) -> "_MockResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

        def _mock_urlopen(req: Any) -> _MockResp:
            attempts["n"] += 1
            if attempts["n"] < 3:
                return _MockResp(_json.dumps({"code": 20002, "msg": "rate limit"}).encode("utf-8"))
            return _MockResp(_json.dumps({"code": 0, "data": {"ok_flag": True}}).encode("utf-8"))

        with patch.object(cli, "_urlopen", side_effect=_mock_urlopen):
            res = cli._post("wiki/v1/get_media_info", {"media_id": "m1"})
            self.assertEqual(res.get("ok_flag"), True)
            self.assertEqual(attempts["n"], 3)

        # 2. Exhausting code=20002 in sync_ima_kb_to_vault must record failed=1, stub_count=0, and preserve prior file
        fake = _FakeImaClient()
        fake.folders = {
            "": [
                {"media_id": "m_keep", "media_type": 7, "title": "保留原文.md", "update_time": "2026-12-01T00:00:00Z"},
            ]
        }
        fake.file_bytes = {"m_keep": ("真实完整正文内容".encode("utf-8"), "text/markdown")}
        with tempfile.TemporaryDirectory() as td:
            vdir = Path(td) / "v_rate"
            init_vault(vdir, layout="zh", name="限频保护")
            res_ok = sync_ima_kb_to_vault(client=fake, kb_id="kb_1", kb_name="限频保护", vault_dir=vdir)
            self.assertEqual(res_ok["synced"], 1)
            self.assertEqual(res_ok["stub_count"], 0)

            def _post_rate_limited(path: str, payload: dict[str, Any]) -> dict[str, Any]:
                if path.lstrip("/") == "wiki/v1/get_media_info":
                    raise ImaOpenApiError("ima OpenAPI 返回错误（code=20002）：rate limit", status_code=200, api_code=20002)
                return _FakeImaClient._post(fake, path, payload)

            with patch.object(fake, "_post", side_effect=_post_rate_limited):
                res_fail = sync_ima_kb_to_vault(client=fake, kb_id="kb_1", kb_name="限频保护", vault_dir=vdir, force=True)
                self.assertEqual(res_fail["failed"], 1)
                self.assertEqual(res_fail["stub_count"], 0)
                cfg = VaultConfig.load(vdir)
                self.assertIn("真实完整正文内容", (cfg.sources_root / "保留原文.md").read_text(encoding="utf-8"))

        # 3. Fast-fail on 3 consecutive code=220030 subscribed KB errors across a 20-item KB
        fake_sub = _FakeImaClient()
        fake_sub.folders = {
            "": [
                {"media_id": f"sub_{i:02d}", "media_type": 6, "title": f"订阅文章-{i:02d}"}
                for i in range(20)
            ]
        }
        media_calls = {"n": 0}

        def _post_sub_denied(path: str, payload: dict[str, Any]) -> dict[str, Any]:
            if path.lstrip("/") == "wiki/v1/get_media_info":
                media_calls["n"] += 1
                raise ImaOpenApiError(
                    "ima OpenAPI 返回错误（code=220030）：没有权限通过skill获取订阅知识库的文件，请前往ima客户端尝试",
                    status_code=200,
                    api_code=220030,
                )
            return _FakeImaClient._post(fake_sub, path, payload)

        with patch.object(fake_sub, "_post", side_effect=_post_sub_denied):
            with tempfile.TemporaryDirectory() as td:
                vdir = Path(td) / "v_sub"
                init_vault(vdir, layout="zh", name="订阅测试")
                with self.assertRaises(ImaOpenApiError) as ctx:
                    sync_ima_kb_to_vault(client=fake_sub, kb_id="kb_sub", kb_name="订阅测试", vault_dir=vdir)
                self.assertEqual(ctx.exception.api_code, 220030)
                self.assertEqual(media_calls["n"], 3)

        # 4. WeChat anti-bot HTML converted to stub_only markdown + skipped by plan_compilation
        fake_wx = _FakeImaClient()
        fake_wx.folders = {
            "": [
                {"media_id": "wx_captcha", "media_type": 6, "title": "被拦截文章"},
                {"media_id": "real_doc", "media_type": 7, "title": "正常文档.md"},
            ]
        }

        def _post_wx(path: str, payload: dict[str, Any]) -> dict[str, Any]:
            clean = path.lstrip("/")
            if clean == "wiki/v1/get_media_info":
                mid = str(payload.get("media_id") or "")
                if mid == "wx_captcha":
                    return {"media_type": 6, "url_info": {"url": "https://mp.weixin.qq.com/s?__biz=abc&mid=1"}}
                return {"media_type": 7, "url_info": {"url": "https://pkb.ima.myqcloud.com/real_doc.md"}}
            return _FakeImaClient._post(fake_wx, path, payload)

        def _dl_wx(url: str, *, extra_headers: dict[str, str] | None = None, max_bytes: int = 1024 * 1024) -> tuple[bytes, str]:
            if "mp.weixin.qq.com" in url:
                html = "<html><body><h2>环境异常</h2><p>当前环境异常，完成验证后即可继续访问</p><a href='#'>去验证</a></body></html>"
                return html.encode("utf-8"), "text/html; charset=utf-8"
            return "# 正常文档\n\n这里是完整的真实文档正文内容，包含足够多的有效信息用于测试整理。".encode("utf-8"), "text/markdown"

        with patch.object(fake_wx, "_post", side_effect=_post_wx), patch.object(fake_wx, "download_signed_url", side_effect=_dl_wx):
            with tempfile.TemporaryDirectory() as td:
                vdir = Path(td) / "v_wx"
                init_vault(vdir, layout="zh", name="微信拦截测试")
                res_wx = sync_ima_kb_to_vault(client=fake_wx, kb_id="kb_wx", kb_name="微信拦截测试", vault_dir=vdir)
                self.assertEqual(res_wx["stub_count"], 1)
                self.assertEqual(res_wx["stub_items"][0]["media_id"], "wx_captcha")
                cfg = VaultConfig.load(vdir)
                stub_rel = res_wx["stub_items"][0]["rel_path"]
                self.assertTrue(stub_rel.endswith(".md"))
                stub_txt = (cfg.sources_root / stub_rel).read_text(encoding="utf-8")
                self.assertIn('sync_quality: "stub_only"', stub_txt)
                self.assertIn("https://mp.weixin.qq.com/s?__biz=abc&mid=1", stub_txt)
                self.assertNotIn("完成验证后即可继续访问", stub_txt)

                sync_vault(vdir, force=True)
                plan = plan_compilation(vdir)
                uncompiled = list(plan.get("uncompiled_sources") or [])
                self.assertTrue(any("正常文档.md" in s for s in uncompiled))
                self.assertFalse(any("被拦截文章" in s for s in uncompiled))

    def test_note_chrome_url_extraction_and_stub_upgrade_mirror_preservation(self) -> None:
        from wiki_context.sync import sync_vault
        import json as _json

        # 1. media_type=11 with notebook_ext_info=None in list -> calls get_media_info -> get_note_content(notebook_id)
        fake = _FakeImaClient()
        fake.folders = {
            "": [
                {
                    "media_id": "note_cls1_abc_7468563619149421",
                    "media_type": 11,
                    "title": "个人备忘笔记",
                    "notebook_ext_info": None,
                }
            ]
        }
        note_calls: list[str] = []

        def _post_note(path: str, payload: dict[str, Any]) -> dict[str, Any]:
            clean = path.lstrip("/")
            if clean == "wiki/v1/get_media_info":
                return {
                    "media_type": 11,
                    "url_info": {"url": "chrome://note?docid=7468563619149421&media_id=note_cls1_abc_7468563619149421"},
                    "notebook_ext_info": {"notebook_id": "7468563619149421"},
                }
            if clean == "note/v1/get_doc_content":
                nid = str(payload.get("note_id") or "")
                note_calls.append(nid)
                if nid != "7468563619149421":
                    raise ImaOpenApiError("ima OpenAPI 返回错误（code=210005）：GetNoteContent not author", api_code=210005)
                return {"content": "这是个人笔记的完整正文内容。"}
            return _FakeImaClient._post(fake, path, payload)

        with patch.object(fake, "_post", side_effect=_post_note):
            with tempfile.TemporaryDirectory() as td:
                vdir = Path(td) / "v_note"
                init_vault(vdir, layout="zh", name="笔记提取测试")
                res = sync_ima_kb_to_vault(client=fake, kb_id="kb_1", kb_name="笔记提取测试", vault_dir=vdir)
                self.assertEqual(res["failed"], 0)
                self.assertEqual(res["stub_count"], 0)
                self.assertEqual(note_calls, ["7468563619149421"])
                cfg = VaultConfig.load(vdir)
                md = (cfg.sources_root / "个人备忘笔记.md").read_text(encoding="utf-8")
                self.assertIn("这是个人笔记的完整正文内容。", md)

        # 2. Upgrading stub report.pdf.md -> real report.pdf must NOT delete 史料_md/report.pdf.md
        with tempfile.TemporaryDirectory() as td:
            vdir = Path(td) / "v_upgrade"
            init_vault(vdir, layout="zh", name="升级镜像保留")
            cfg = VaultConfig.load(vdir)
            stub_src = cfg.sources_root / "report.pdf.md"
            stub_src.write_text("# report.pdf\n\nplaceholder stub\n", encoding="utf-8")
            rep1 = sync_vault(vdir, force=True, rebuild=True)
            self.assertEqual(rep1["index"]["docs"], 1)
            self.assertTrue((cfg.mirrors_root / "report.pdf.md.md").is_file())

            # Upgrade: remove report.pdf.md, add real report.pdf (using plain-text/html or mocked extract)
            stub_src.unlink()
            real_src = cfg.sources_root / "report.pdf"
            real_src.write_bytes(b"%PDF-1.4 mock")
            from wiki_context.extract import ExtractedDocument

            mock_doc = ExtractedDocument(
                method="native-pdf",
                markdown="# Real Report\n\nFull extracted PDF text content for indexing.",
                pages=[{"page_num": 0, "page_label": "1", "blocks": [{"type": "Text", "content": "Full extracted PDF text content for indexing."}]}],
                page_count=1,
                text_char_count=56,
                usable=True,
            )
            with patch("wiki_context.sync.supports_native", return_value=True), patch(
                "wiki_context.sync.extract_document", return_value=mock_doc
            ):
                rep2 = sync_vault(vdir, force=False, rebuild=True)
            self.assertTrue((cfg.mirrors_root / "report.pdf.md").is_file())
            self.assertEqual(rep2["index"]["docs"], 1)
            cur = _json.loads((cfg.index_root / "current.json").read_text(encoding="utf-8"))
            summary = _json.loads((cfg.index_root / cur["generation_id"] / "summary.json").read_text(encoding="utf-8"))
            self.assertIn("native-pdf", summary.get("by_converter", {}))


if __name__ == "__main__":
    unittest.main()
