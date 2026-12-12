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
from wiki_context.ima_sync import ImaClient, sync_ima_kb_to_vault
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
            self.addCleanup(state.close)
            with patch("wiki_context.console.ImaClient", return_value=fake_client):
                saved = state.save_ima_credentials("sample-cid-1001", "sample-val-2002", verify=True)
                self.assertTrue(saved["has_credentials"])
                self.assertIn("****", saved["api_key_masked"])

                cred_path = root / "cfg" / "ima_credentials.json"
                self.assertTrue(cred_path.exists())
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
            self.addCleanup(state.close)
            with patch("wiki_context.console.ImaClient", return_value=client):
                state.save_ima_credentials("sample-cid-1001", "sample-val-2002", verify=True)
                conn = state.connect_ima_kb(kb_id="kb_001", kb_name="测试ima", sync_now=False, async_sync=False)
            with patch("wiki_context.console.sync_ima_kb_to_vault") as m_ima:
                state.sync_registered_vault(conn["vault_id"], trigger="watcher")
                m_ima.assert_not_called()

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


if __name__ == "__main__":
    unittest.main()
