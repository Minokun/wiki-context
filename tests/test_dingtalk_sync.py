from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from wiki_context.assistant import CancelToken
from wiki_context.assistant_tools import AgentToolExecutor, EvidencePool
from wiki_context.config import VaultConfig
from wiki_context.console import ConsoleState, create_console_server
from wiki_context.context import PrefixACLPolicy, Principal
from wiki_context.dingtalk_sync import (
    SYNC_STATE_FILENAME,
    _assemble_minutes_markdown,
    _extract_list_and_completeness,
    _strip_inline_html_wrappers,
    redact_sensitive_text,
    sync_dingtalk_minutes_to_vault,
    sync_dingtalk_wiki_to_vault,
)
from wiki_context.indexer import extract_doc_meta
from wiki_context.dws_client import DwsBinaryManager, DwsError, DwsReadOnlyRunner
from wiki_context.gateway import MultiVaultGateway, TokenRegistry
from wiki_context.mcp_server import KBService
from wiki_context.scaffold import init_vault


class _MockWikiRunner:
    def __init__(self, *, node_list_payload: dict, node_meta_map: dict | None = None, docs: dict | None = None):
        self.node_list_payload = node_list_payload
        self.node_meta_map = node_meta_map or {}
        self.docs = docs or {}

    def run_json(self, service: str, subcommand: str, args: list[str] | None = None, **_kwargs):
        extra = args or []
        if (service, subcommand) == ("auth", "status"):
            return {"authenticated": True, "token_valid": True}
        if (service, subcommand) == ("wiki", "+node-list"):
            return self.node_list_payload
        if (service, subcommand) == ("wiki", "+node-get"):
            nid = extra[extra.index("--node") + 1]
            return self.node_meta_map.get(nid, {})
        if (service, subcommand) == ("doc", "+fetch"):
            nid = extra[extra.index("--node") + 1]
            val = self.docs.get(nid)
            if isinstance(val, Exception):
                raise val
            return {"markdown": val or "# Empty"}
        raise AssertionError(f"Unexpected call: {service} {subcommand} {extra}")

    def run_in_stage_dir(self, *_args, **_kwargs):
        raise AssertionError("No download expected in this mock")


class _MockMinutesRunner:
    def __init__(self, items: list[dict], *, complete: bool = True):
        self.items = items
        self.complete = complete
        self.stage_calls: list[list[str]] = []
        self._tmp_dirs: list[Path] = []

    def run_json(self, service: str, subcommand: str, _args: list[str] | None = None, **_kwargs):
        if (service, subcommand) == ("auth", "status"):
            return {"authenticated": True, "token_valid": True}
        if service == "minutes" and (subcommand.startswith("+list-") or subcommand == "+search"):
            return {"items": self.items, "complete": self.complete}
        raise AssertionError(f"Unexpected call: {service} {subcommand}")

    def run_in_stage_dir(self, service: str, subcommand: str, args_builder, *, rel_output: str, **_kwargs):
        assert (service, subcommand) == ("minutes", "+export-pack")
        args = args_builder(rel_output)
        self.stage_calls.append(args)
        assert "--include-media" not in args
        sdir = Path(tempfile.mkdtemp(prefix="mock-min-"))
        self._tmp_dirs.append(sdir)
        pack = sdir / "pack"
        pack.mkdir(parents=True, exist_ok=True)
        (pack / "summary.md").write_text("讨论了 Q4 发布计划。", encoding="utf-8")
        (pack / "transcript.md").write_text("张三：下周上线。", encoding="utf-8")
        return {"redactionCount": 2}, sdir, [pack / "summary.md", pack / "transcript.md"]


class TestDingTalkSync(unittest.TestCase):
    def test_incomplete_page_never_deletes_existing_mirror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault"
            init_vault(vdir, layout="zh", name="钉钉测试库")
            cfg = VaultConfig.load(vdir)
            old_file = cfg.sources_root / "旧文档__n_old.md"
            old_file.write_text("# Old\n", encoding="utf-8")
            (vdir / SYNC_STATE_FILENAME).write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "profile": "c1:u1",
                        "source_type": "dingtalk_wiki",
                        "target_id": "ws1",
                        "items": {
                            "n_old": {
                                "rel_path": "旧文档__n_old.md",
                                "hash": "abc",
                                "updated_at": "2026-12-01",
                                "kind": "adoc",
                                "status": "synced",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            # autoPageComplete=False -> must keep old_file intact!
            runner = _MockWikiRunner(
                node_list_payload={
                    "autoPageComplete": False,
                    "nodes": [{"nodeId": "n_new", "name": "新文档", "extension": "adoc"}],
                },
                docs={"n_new": "# New Doc"},
            )
            rep = sync_dingtalk_wiki_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                workspace_id="ws1",
                workspace_name="测试空间",
                vault_dir=vdir,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep["status"], "PARTIAL_STALE")
            self.assertEqual(rep["deleted_count"], 0)
            self.assertTrue(old_file.is_file())

    def test_dlink_cycle_and_nontext_stub_cards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault"
            init_vault(vdir, layout="zh", name="钉钉防环库")
            runner = _MockWikiRunner(
                node_list_payload={
                    "autoPageComplete": True,
                    "nodes": [
                        {
                            "nodeId": "link_a",
                            "name": "循环链接",
                            "extension": "dlink",
                            "linkSourceInfo": {"nodeId": "link_b"},
                        },
                        {"nodeId": "mind_1", "name": "脑图", "extension": "amind"},
                        {"nodeId": "denied_1", "name": "受限文档", "extension": "adoc"},
                    ],
                },
                node_meta_map={
                    "link_b": {"nodeId": "link_b", "extension": "dlink", "linkSourceInfo": {"nodeId": "link_a"}}
                },
                docs={"denied_1": DwsError("无下载权限", category="api")},
            )
            rep = sync_dingtalk_wiki_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                workspace_id="ws2",
                workspace_name="防环测试",
                vault_dir=vdir,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep["stub_count"], 3)
            # 0 synced, 0 skipped, non-empty list with download error -> honest FAILED terminal state
            self.assertEqual(rep["status"], "FAILED")
            self.assertFalse(rep["ok"])
            cfg = VaultConfig.load(vdir)
            md_files = list(cfg.sources_root.glob("*.md"))
            self.assertEqual(len(md_files), 3)
            combined = "\n".join(p.read_text(encoding="utf-8") for p in md_files)
            self.assertIn("循环", combined)
            self.assertIn("amind", combined)
            self.assertIn("无下载权限", combined)

    def test_minutes_skips_transcribing_and_saves_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault"
            init_vault(vdir, layout="zh", name="钉钉听记库")
            items = [
                {"taskUuid": f"m_{i:02d}", "title": f"周会{i}", "status": "ready", "startTime": "2026-12-10"}
                for i in range(11)
            ]
            items.append({"taskUuid": "m_pending", "title": "转写中会议", "status": "transcribing"})
            runner = _MockMinutesRunner(items, complete=True)
            rep = sync_dingtalk_minutes_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                scope="all",
                days=30,
                vault_name="听记",
                vault_dir=vdir,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep["synced_count"], 11)
            self.assertEqual(rep["pending_count"], 1)
            self.assertEqual(rep["status"], "PARTIAL_SAVED")
            self.assertFalse(rep["ok"])
            cfg = VaultConfig.load(vdir)
            matches = list(cfg.sources_root.glob("minutes/2026-12/2026-12-10_周会0__m_00.md"))
            self.assertEqual(len(matches), 1)
            sample = matches[0].read_text(encoding="utf-8")
            self.assertIn("source_type: dingtalk_minutes", sample)
            self.assertIn("redaction_count: 2", sample)
            self.assertIn("讨论了 Q4 发布计划", sample)
            self.assertIn("摘要内嵌图片未离线保存", sample)

    def test_nested_data_envelope_and_doc_scope_flag(self) -> None:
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
            seen_calls: list[tuple[str, str, list[str]]] = []

            class _FakeRunner:
                def run_json(self, svc: str, sub: str, args: list[str] | None = None, **_kw):
                    seen_calls.append((svc, sub, list(args or [])))
                    if (svc, sub) == ("auth", "status"):
                        return {"authenticated": True, "token_valid": True}
                    if (svc, sub) == ("wiki", "+space-list"):
                        return {
                            "ok": True,
                            "outcome": "success",
                            "data": {
                                "spaces": [
                                    {"workspaceId": "ws_org", "name": "组织研发库", "url": "https://alidocs.dingtalk.com/1"}
                                ],
                                "autoPageComplete": True,
                            },
                        }
                    if (svc, sub) == ("minutes", "+search"):
                        return {
                            "ok": True,
                            "data": {
                                "minutes": [
                                    {"taskUuid": "m1", "title": "项目周会", "startTime": 1765353600000, "status": "ready"}
                                ],
                                "complete": True,
                            },
                        }
                    if (svc, sub) == ("minutes", "tag"):
                        return {"ok": True, "result": {"tags": [{"tagId": "t1", "name": "研发"}]}}
                    if (svc, sub) == ("wiki", "+node-list"):
                        return {
                            "ok": True,
                            "data": {
                                "nodes": [{"nodeId": "doc1", "name": "架构说明", "extension": "adoc"}],
                                "autoPageComplete": True,
                            },
                        }
                    if (svc, sub) == ("doc", "+fetch"):
                        return {"ok": True, "data": {"markdown": "# Arch"}}
                    return {}

            state.dws_runner = _FakeRunner()  # type: ignore[assignment]
            try:
                wikis = state.list_dingtalk_wikis(scope="org")
                self.assertEqual(len(wikis["spaces"]), 1)
                self.assertEqual(wikis["spaces"][0]["name"], "组织研发库")
                self.assertTrue(wikis["complete"])

                prev = state.preview_dingtalk_minutes(scope="all", days=30)
                self.assertEqual(prev["count"], 1)
                self.assertEqual(prev["sample_items"][0]["title"], "项目周会")
                self.assertRegex(prev["sample_items"][0]["recorded_at"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
                self.assertEqual(prev["tags"], [{"tag_id": "t1", "name": "研发"}])

                vdir = Path(tmp) / "vault_nested"
                init_vault(vdir, layout="zh", name="嵌套库")
                rep = sync_dingtalk_wiki_to_vault(
                    state.dws_runner,  # type: ignore[arg-type]
                    profile="c1:u1",
                    workspace_id="ws_org",
                    workspace_name="组织研发库",
                    vault_dir=vdir,
                    request_interval=0,
                    sleep_fn=lambda _s: None,
                    skip_vault_index=True,
                )
                self.assertEqual(rep["synced_count"], 1)
                fetch_calls = [args for svc, sub, args in seen_calls if (svc, sub) == ("doc", "+fetch")]
                self.assertEqual(len(fetch_calls), 1)
                self.assertIn("--scope", fetch_calls[0])
                self.assertNotIn("--mode", fetch_calls[0])
            finally:
                state.close()

    def test_readonly_sync_vault_blocks_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = ConsoleState(
                config_dir=Path(tmp) / "cfg",
                client_home=Path(tmp) / "home",
                defer_vault_hydration=True,
                enable_watcher=False,
            )
            for stype in ("dingtalk_wiki", "dingtalk_minutes"):
                vid = f"dt-{stype}"
                vdir = state.vaults_dir / vid
                init_vault(vdir, layout="zh", name=vid)
                state._mutate_state(
                    lambda tx, _vid=vid, _st=stype, _vd=vdir: tx.console["vaults"].append(
                        {
                            "id": _vid,
                            "kind": "local",
                            "source_type": _st,
                            "sensitive": True,
                            "path": str(_vd),
                            "name": _vid,
                        }
                    )
                )
                with self.assertRaises(ValueError):
                    state.import_vault_urls(vault_id=vid, urls=["https://example.com"])
                with self.assertRaises(ValueError):
                    state.import_vault_content(vault_id=vid, content="# test")

            server = create_console_server(state, host="127.0.0.1", port=0)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                boot = json.loads(urllib.request.urlopen(f"{base}/api/bootstrap", timeout=5).read().decode("utf-8"))
                req = urllib.request.Request(
                    f"{base}/api/assistant/workspace/save-wiki",
                    data=json.dumps({"vault_id": "dt-dingtalk_wiki", "title": "bad"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-WCTX-CSRF": boot["csrfToken"]},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
                err_body = ctx.exception.read().decode("utf-8", errors="replace")
                ctx.exception.close()
                self.assertIn("只读同步库", err_body)
            finally:
                server.shutdown()
                server.server_close()
                state.close()

    def test_wiki_sync_emits_all_progress_phases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_prog"
            init_vault(vdir, layout="zh", name="进度测试库")
            runner = _MockWikiRunner(
                node_list_payload={
                    "autoPageComplete": True,
                    "nodes": [
                        {"nodeId": "d1", "name": "文档一", "extension": "adoc"},
                        {"nodeId": "d2", "name": "文档二", "extension": "adoc"},
                    ],
                },
                docs={"d1": "# One\n\nContent one.", "d2": "# Two\n\nContent two."},
            )
            events: list[dict] = []
            rep = sync_dingtalk_wiki_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                workspace_id="ws_prog",
                workspace_name="进度空间",
                vault_dir=vdir,
                request_interval=0,
                sleep_fn=lambda _s: None,
                on_progress=lambda ev: events.append(dict(ev)),
                skip_vault_index=False,
            )
            self.assertEqual(rep["synced_count"], 2)
            phases = [ev.get("phase") for ev in events]
            for expected in ("listing", "fetching", "extracting", "rebuilding_index"):
                self.assertIn(expected, phases)
            fetch_events = [ev for ev in events if ev.get("phase") == "fetching" and ev.get("total") == 2]
            self.assertGreaterEqual(len(fetch_events), 2)

    def test_start_sync_job_exposes_and_clears_sync_job_in_list_vaults(self) -> None:
        import time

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
            vid = "dt-sync-ui"
            vdir = state.vaults_dir / vid
            init_vault(vdir, layout="zh", name="同步状态库")
            state._mutate_state(
                lambda tx: tx.console["vaults"].append(
                    {
                        "id": vid,
                        "kind": "local",
                        "source_type": "dingtalk_wiki",
                        "dingtalk_profile": "c1:u1",
                        "dingtalk_target_id": "ws_ui",
                        "sensitive": True,
                        "path": str(vdir),
                        "name": "同步状态库",
                    }
                )
            )
            gate = threading.Event()
            entered = threading.Event()

            class _SlowRunner:
                def run_json(self, svc: str, sub: str, _args: list[str] | None = None, **_kw):
                    if (svc, sub) == ("auth", "status"):
                        return {"authenticated": True, "token_valid": True}
                    if (svc, sub) == ("wiki", "+node-list"):
                        entered.set()
                        gate.wait(timeout=5)
                        return {
                            "autoPageComplete": True,
                            "nodes": [{"nodeId": "n1", "name": "说明", "extension": "adoc"}],
                        }
                    if (svc, sub) == ("doc", "+fetch"):
                        return {"markdown": "# Note\n\nBody text."}
                    return {}

            state.dws_runner = _SlowRunner()  # type: ignore[assignment]
            try:
                job = state.start_sync_job(vid, force=False, trigger="manual")
                self.assertEqual(job["status"], "running")
                self.assertEqual(job["progress"]["phase"], "starting")
                self.assertTrue(entered.wait(timeout=5))

                # Wait briefly for progress update to reach listing phase
                live_vault = None
                for _ in range(20):
                    vaults = state.list_vaults_detailed(skip_remote_probe=True)
                    live_vault = next(v for v in vaults if v["id"] == vid)
                    sj = live_vault.get("sync_job")
                    if sj and sj.get("progress", {}).get("phase") == "listing":
                        break
                    time.sleep(0.05)

                self.assertIsNotNone(live_vault)
                sj = live_vault.get("sync_job")
                self.assertIsNotNone(sj)
                self.assertEqual(sj["job_id"], job["job_id"])
                self.assertEqual(sj["status"], "running")
                self.assertEqual(sj["progress"]["phase"], "listing")

                # Mutating returned copy must not mutate internal job record
                sj["progress"]["phase"] = "corrupted"
                fresh_job = state.get_job(job["job_id"])
                self.assertEqual(fresh_job["progress"]["phase"], "listing")

                gate.set()
                for _ in range(100):
                    st = state.get_job(job["job_id"])
                    if st["status"] != "running":
                        break
                    time.sleep(0.05)
                self.assertEqual(state.get_job(job["job_id"])["status"], "done")

                after_vaults = state.list_vaults_detailed(skip_remote_probe=True)
                after_vault = next(v for v in after_vaults if v["id"] == vid)
                self.assertNotIn("sync_job", after_vault)
            finally:
                gate.set()
                state.close()

    def test_hydrating_vault_keeps_display_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = ConsoleState(
                config_dir=Path(tmp) / "cfg",
                client_home=Path(tmp) / "home",
                defer_vault_hydration=True,
                enable_watcher=False,
            )
            try:
                vid = "wiki-dt-wiki"
                vdir = state.vaults_dir / vid
                init_vault(vdir, layout="zh", name="我的文档")
                state._mutate_state(
                    lambda tx: tx.console["vaults"].append(
                        {
                            "id": vid,
                            "kind": "local",
                            "source_type": "dingtalk_wiki",
                            "name": "我的文档",
                            "path": str(vdir),
                        }
                    )
                )
                with state._lock:
                    state._hydrating_vaults.add(vid)
                vaults = state.list_vaults_detailed(skip_remote_probe=True)
                row = next(v for v in vaults if v["id"] == vid)
                self.assertEqual(row["name"], "我的文档")
                self.assertTrue(row["hydrating"])
            finally:
                state.close()

    def test_reconnect_reuses_matching_dir_and_avoids_disk_collision(self) -> None:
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

            class _FakeSpaceRunner:
                def run_json(self, svc: str, sub: str, _args: list[str] | None = None, **_kw):
                    if (svc, sub) == ("wiki", "+space-list"):
                        return {"data": {"spaces": [{"workspaceId": "ws_1", "name": "我的文档"}], "autoPageComplete": True}}
                    return {}

            state.dws_runner = _FakeSpaceRunner()  # type: ignore[assignment]
            try:
                res1 = state.connect_dingtalk_source(
                    source_type="dingtalk_wiki",
                    target_id="ws_1",
                    name="我的文档",
                    sync_now=False,
                )
                vid1 = res1["vault_id"]
                vdir1 = Path(res1["path"])
                # Write sync state + a marker file to simulate previously synced vault
                (vdir1 / SYNC_STATE_FILENAME).write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "profile": "c1:u1",
                            "source_type": "dingtalk_wiki",
                            "target_id": "ws_1",
                            "items": {},
                        }
                    ),
                    encoding="utf-8",
                )
                cfg1 = VaultConfig.load(vdir1)
                marker = cfg1.sources_root / "保留文件.md"
                marker.write_text("# Keep\n", encoding="utf-8")

                # Remove without cleanup -> directory stays, connected_map becomes empty
                rem = state.remove_vault_detailed(vid1, cleanup_workspace=False)
                self.assertTrue(rem["removed"])
                self.assertFalse(rem["workspace_cleaned"])
                self.assertTrue(vdir1.is_dir())
                self.assertEqual(state.list_dingtalk_wikis(scope="org")["connected_map"], {})

                # Reconnect same space -> reuses vid1 without FileExistsError and preserves files
                res2 = state.connect_dingtalk_source(
                    source_type="dingtalk_wiki",
                    target_id="ws_1",
                    name="我的文档（新名）",
                    sync_now=False,
                )
                self.assertEqual(res2["vault_id"], vid1)
                self.assertTrue(marker.is_file())
                self.assertEqual(VaultConfig.load(vdir1).name, "我的文档（新名）")

                # Remove again with cleanup_workspace=True -> deletes uncurated managed DingTalk workspace
                rem_clean = state.remove_vault_detailed(vid1, cleanup_workspace=True)
                self.assertTrue(rem_clean["removed"])
                self.assertTrue(rem_clean["workspace_cleaned"])
                self.assertFalse(vdir1.exists())

                # Simulate an unrelated non-empty folder colliding with slugified ID -> picks non-colliding ID
                collide_dir = state.vaults_dir / "wiki-dt-wiki"
                collide_dir.mkdir(parents=True, exist_ok=True)
                (collide_dir / "unrelated.txt").write_text("hi", encoding="utf-8")
                res3 = state.connect_dingtalk_source(
                    source_type="dingtalk_wiki",
                    target_id="ws_2",
                    name="算法部",
                    sync_now=False,
                )
                self.assertNotEqual(res3["vault_id"], "wiki-dt-wiki")
                self.assertTrue((Path(res3["path"]) / "vault.json").is_file())
                self.assertTrue((collide_dir / "unrelated.txt").is_file())
            finally:
                state.close()

    def test_doc_content_v1_envelope_indexing_skip_and_self_heal(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_v1"
            init_vault(vdir, layout="zh", name="真实信封库")
            fetch_calls = 0

            class _DocV1Runner:
                def run_json(self, svc: str, sub: str, _args: list[str] | None = None, **_kw):
                    nonlocal fetch_calls
                    if (svc, sub) == ("auth", "status"):
                        return {"authenticated": True, "token_valid": True}
                    if (svc, sub) == ("wiki", "+node-list"):
                        return {
                            "ok": True,
                            "data": {
                                "autoPageComplete": True,
                                "nodes": [
                                    {
                                        "nodeId": "node_okr",
                                        "name": "项目OKR",
                                        "extension": "adoc",
                                        "updateTime": 1789118114000,
                                        "docUrl": "https://alidocs.dingtalk.com/i/nodes/node_okr",
                                    }
                                ],
                            },
                        }
                    if (svc, sub) == ("doc", "+fetch"):
                        fetch_calls += 1
                        return {
                            "complete": True,
                            "contractVersion": "doc.content.v1",
                            "status": "success",
                            "content": {
                                "markdown": "## 第一节\n\n真实正文内容，用于验证全文索引。",
                                "title": "项目OKR",
                                "docUrl": "https://alidocs.dingtalk.com/i/nodes/node_okr",
                            },
                        }
                    raise AssertionError(f"Unexpected call: {svc} {sub}")

            runner = _DocV1Runner()
            rep1 = sync_dingtalk_wiki_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                workspace_id="ws_v1",
                workspace_name="OKR空间",
                vault_dir=vdir,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=False,
            )
            self.assertEqual(rep1["synced_count"], 1)
            self.assertEqual(fetch_calls, 1)

            cfg = VaultConfig.load(vdir)
            md_files = list(cfg.sources_root.glob("*.md"))
            self.assertEqual(len(md_files), 1)
            txt = md_files[0].read_text(encoding="utf-8")
            self.assertIn("# 项目OKR", txt)
            self.assertIn("真实正文内容，用于验证全文索引。", txt)
            self.assertIn("https://alidocs.dingtalk.com/i/nodes/node_okr", txt)

            dbs = list(vdir.rglob("bm25.sqlite"))
            self.assertEqual(len(dbs), 1)
            con = sqlite3.connect(str(dbs[0]))
            try:
                self.assertGreaterEqual(con.execute("SELECT count(*) FROM doc_meta").fetchone()[0], 1)
            finally:
                con.close()

            st = json.loads((vdir / SYNC_STATE_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(st["items"]["node_okr"]["updated_at"], "1789118114000")
            self.assertGreater(st["items"]["node_okr"]["body_len"], 0)

            # 2nd sync with same updateTime and body_len > 0 skips re-fetch
            rep2 = sync_dingtalk_wiki_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                workspace_id="ws_v1",
                workspace_name="OKR空间",
                vault_dir=vdir,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep2["skipped_count"], 1)
            self.assertEqual(fetch_calls, 1)

            # Legacy empty entry (body_len missing/0) self-heals instead of skipping
            st["items"]["node_okr"]["body_len"] = 0
            (vdir / SYNC_STATE_FILENAME).write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
            rep3 = sync_dingtalk_wiki_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                workspace_id="ws_v1",
                workspace_name="OKR空间",
                vault_dir=vdir,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep3["synced_count"], 1)
            self.assertEqual(fetch_calls, 2)

    def test_sensitive_dingtalk_vault_syncs_and_lists_without_env_guard_in_console(self) -> None:
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"WCTX_USER", "WIKI_USER", "KB_USER", "WCTX_INTERNAL_MODEL"}
        }
        with mock.patch.dict(os.environ, clean_env, clear=True):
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
                state.save_llm_compiler_config(
                    {
                        "provider": "custom",
                        "protocol": "openai",
                        "base_url": "https://api.example.com/v1",
                        "model": "cloud-model",
                        "api_key": "sk-cloud-test",
                    }
                )
                state.dws_runner = _MockWikiRunner(  # type: ignore[assignment]
                    node_list_payload={
                        "autoPageComplete": True,
                        "nodes": [
                            {
                                "nodeId": "s1",
                                "name": "敏感测试文档",
                                "extension": "adoc",
                                "updateTime": 1789118114000,
                                "docUrl": "https://alidocs.dingtalk.com/i/nodes/s1",
                            }
                        ],
                    },
                    docs={"s1": "## 摘要\n\n敏感库正文内容，用于验证桌面端正常同步与展示。"},
                )
                try:
                    # 1. Default DingTalk vault is non-sensitive so cloud LLMs can query/compile immediately
                    conn_pub = state.connect_dingtalk_source(
                        source_type="dingtalk_wiki",
                        target_id="ws_pub",
                        name="默认钉钉库",
                        sync_now=False,
                    )
                    vid_pub = conn_pub["vault_id"]
                    vdir_pub = Path(conn_pub["path"])
                    self.assertFalse(VaultConfig.load(vdir_pub).sensitive)

                    asst_cfg_pub = state.get_assistant_config()
                    self.assertTrue(asst_cfg_pub["vaults"][vid_pub]["enabled"])
                    self.assertTrue(asst_cfg_pub["vaults"][vid_pub]["authorized"])
                    self.assertEqual(asst_cfg_pub["vaults"][vid_pub]["blocked_reason"], "")

                    rep_pub = state.sync_registered_vault(vid_pub, force=False, trigger="manual")
                    self.assertEqual(rep_pub["vault_id"], vid_pub)
                    row_pub = next(
                        v for v in state.list_vaults_detailed(skip_remote_probe=True) if v["id"] == vid_pub
                    )
                    self.assertTrue(row_pub["ready"])
                    self.assertGreaterEqual(row_pub["docs"], 1)
                    self.assertFalse(row_pub["sensitive"])

                    # 2. Explicit sensitive=True opt-in stays blocked from auto-enable under cloud LLM,
                    # yet ConsoleState sync/list still work without WCTX_USER/WCTX_INTERNAL_MODEL
                    conn = state.connect_dingtalk_source(
                        source_type="dingtalk_wiki",
                        target_id="ws_sens",
                        name="敏感钉钉库",
                        sync_now=False,
                        sensitive=True,
                    )
                    vid = conn["vault_id"]
                    vdir = Path(conn["path"])
                    self.assertTrue(VaultConfig.load(vdir).sensitive)

                    asst_cfg = state.get_assistant_config()
                    self.assertFalse(asst_cfg["vaults"][vid]["enabled"])

                    rep = state.sync_registered_vault(vid, force=False, trigger="manual")
                    self.assertEqual(rep["vault_id"], vid)

                    vaults = state.list_vaults_detailed(skip_remote_probe=True)
                    row = next(v for v in vaults if v["id"] == vid)
                    self.assertTrue(row["ready"])
                    self.assertGreaterEqual(row["docs"], 1)
                    self.assertTrue(row["sensitive"])
                    self.assertFalse(row.get("online_error"))

                    # Direct KBService and default MultiVaultGateway MUST still enforce the sensitive env guard
                    with self.assertRaises(PermissionError):
                        KBService(vdir)
                    with self.assertRaises(PermissionError):
                        MultiVaultGateway({"v": vdir}, tokens=TokenRegistry())
                finally:
                    state.close()

    def test_strip_inline_html_wrappers_and_clean_doc_meta(self) -> None:
        import sqlite3

        raw = (
            '# <span style="color: rgb(15, 17, 21);">**一、概述：**</span>\n\n'
            '<font color="red">重点提示</font> 内容\n\n'
            "| 字段 | 内容 |\n|---|---|\n| 状态 | 进行中<br>等待联调 |\n\n"
            "```html\n<span class=\"keep\">代码示例保留</span>\n```\n"
        )
        cleaned = _strip_inline_html_wrappers(raw)
        self.assertNotIn("<span style=", cleaned)
        self.assertNotIn("<font color=", cleaned)
        self.assertIn("# **一、概述：**", cleaned)
        self.assertIn("重点提示 内容", cleaned)
        self.assertIn("进行中<br>等待联调", cleaned)
        self.assertIn('<span class="keep">代码示例保留</span>', cleaned)

        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_html"
            init_vault(vdir, layout="zh", name="清洗测试库")
            runner = _MockWikiRunner(
                node_list_payload={
                    "autoPageComplete": True,
                    "nodes": [{"nodeId": "h1", "name": "Agent", "extension": "adoc", "updateTime": 1789118114000}],
                },
                docs={"h1": raw},
            )
            rep = sync_dingtalk_wiki_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                workspace_id="ws_h",
                workspace_name="HTML空间",
                vault_dir=vdir,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=False,
            )
            self.assertEqual(rep["synced_count"], 1)
            md_files = list(VaultConfig.load(vdir).sources_root.glob("*.md"))
            self.assertEqual(len(md_files), 1)
            body = md_files[0].read_text(encoding="utf-8")
            self.assertNotIn("<span style=", body)
            self.assertIn("进行中<br>等待联调", body)
            self.assertIn('<span class="keep">代码示例保留</span>', body)

            dbs = list(vdir.rglob("bm25.sqlite"))
            con = sqlite3.connect(str(dbs[0]))
            try:
                titles = [r[0] for r in con.execute("SELECT title FROM doc_meta").fetchall()]
            finally:
                con.close()
            self.assertTrue(titles)
            for t in titles:
                self.assertNotIn("<span", t)
                self.assertNotIn("<font", t)

    def test_catalog_aliases_live_inventory_acl_and_citation_norm(self) -> None:
        from wiki_context.sync import sync_vault

        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_cat"
            init_vault(vdir, layout="zh", name="目录测试库")
            cfg = VaultConfig.load(vdir)
            (cfg.sources_root / "公开文档.md").write_text("# 公开说明\n\n允许所有人查看。\n", encoding="utf-8")
            secret_dir = cfg.sources_root / "机密"
            secret_dir.mkdir(parents=True, exist_ok=True)
            (secret_dir / "薪资.md").write_text("# 机密薪资\n\n仅管理员可见。\n", encoding="utf-8")
            (cfg.wiki_root / "公开综述.md").write_text(
                "---\ntitle: 公开综述\nsources:\n  - 史料/公开文档.md\n---\n\n# 公开综述\n内容\n",
                encoding="utf-8",
            )
            (cfg.wiki_root / "机密综述.md").write_text(
                "---\ntitle: 机密综述\nsources:\n  - 史料/机密/薪资.md\n---\n\n# 机密综述\n内容\n",
                encoding="utf-8",
            )
            sync_vault(vdir)

            policy = PrefixACLPolicy(
                {
                    "guest": {"allow": ["史料/公开文档.md"], "deny": ["史料/机密/**"]},
                    "admin": {"allow": ["**"]},
                },
                allow_when_unconfigured=False,
            )
            svc = KBService(vdir, policy=policy)
            try:
                admin = Principal(uid="admin", groups=("admin",))
                guest = Principal(uid="guest", groups=("guest",))

                for alias in ("知识库/目录.md", "wiki/index.md"):
                    res_admin = svc.tool_read({"source": alias}, principal=admin)
                    self.assertNotIn("error", res_admin)
                    self.assertEqual(res_admin["source"], "目录.md")
                    self.assertIn("知识库/公开综述.md", res_admin["text"])
                    self.assertIn("知识库/机密综述.md", res_admin["text"])
                    self.assertIn("史料/公开文档.md", res_admin["text"])
                    self.assertIn("史料/机密/薪资.md", res_admin["text"])

                res_guest = svc.tool_read({"source": "知识库/目录.md"}, principal=guest)
                self.assertNotIn("error", res_guest)
                self.assertIn("知识库/公开综述.md", res_guest["text"])
                self.assertIn("史料/公开文档.md", res_guest["text"])
                self.assertNotIn("知识库/机密综述.md", res_guest["text"])
                self.assertNotIn("史料/机密/薪资.md", res_guest["text"])

                pool = EvidencePool()
                executor = AgentToolExecutor(
                    pool=pool,
                    vault_meta={"v_cat": {"id": "v_cat", "name": "目录测试库", "kind": "local", "sensitive": False}},
                    local_read_fn=lambda _vid, src, start, end, page, mode: svc.tool_read(
                        {
                            "source": src,
                            "mode": mode,
                            **({"start": start} if start is not None else {}),
                            **({"end": end} if end is not None else {}),
                            **({"page_num": page} if page is not None else {}),
                        },
                        principal=admin,
                    ),
                )
                out = executor.execute("kb_read", {"vault": "v_cat", "source": "知识库/目录.md"}, CancelToken())
                self.assertEqual(out["hits_count"], 1)
                cits, _ = pool.snapshot()
                self.assertEqual(cits[0]["source"], "目录.md")
            finally:
                svc.close()

    def test_axls_able_sync_transient_retry_upgrade_and_compiler_skips_stubs(self) -> None:
        from wiki_context.compiler import plan_compilation

        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_tables"
            init_vault(vdir, layout="zh", name="表格与占位测试库")
            cfg = VaultConfig.load(vdir)

            doc_attempts = 0
            sheet_calls = 0
            able_calls = 0

            class _TablesAndRetryRunner:
                def run_json(self, svc: str, sub: str, args: list[str] | None = None, **_kw):
                    nonlocal doc_attempts, sheet_calls, able_calls
                    extra = args or []
                    if (svc, sub) == ("auth", "status"):
                        return {"authenticated": True, "token_valid": True}
                    if (svc, sub) == ("wiki", "+node-list"):
                        return {
                            "autoPageComplete": True,
                            "nodes": [
                                {"nodeId": "n_doc", "name": "临时失败文档", "extension": "adoc", "updateTime": "100"},
                                {"nodeId": "n_axls", "name": "算法能力表", "extension": "axls", "updateTime": "200"},
                                {"nodeId": "n_able", "name": "周报汇总", "extension": "able", "updateTime": "300"},
                                {"nodeId": "n_json", "name": "词表配置", "extension": "json", "updateTime": "400"},
                            ],
                        }
                    if (svc, sub) == ("doc", "+fetch"):
                        doc_attempts += 1
                        if doc_attempts == 1:
                            raise DwsError("文档内容尚未就绪，请稍后重试", category="api")
                        return {"content": {"markdown": "## 正文\n\n重试后成功拉取的文档内容。"}}
                    if (svc, sub) == ("sheet", "list"):
                        sheet_calls += 1
                        return {"sheets": [{"sheetId": "s1", "name": "4C刚性"}, {"sheetId": "s_empty", "name": "空表"}]}
                    if (svc, sub) == ("sheet", "info"):
                        sid = extra[extra.index("--sheet-id") + 1]
                        if sid == "s_empty":
                            return {"nonEmptyRange": {"lastRow": 0, "lastColumn": ""}}
                        return {"nonEmptyRange": {"lastRow": 2, "lastColumn": "C", "range": "A1:C2"}}
                    if (svc, sub) == ("sheet", "range"):
                        return {
                            "cells": [
                                [{"value": "编号"}, {"value": "部件"}, {"value": "备注"}],
                                [{"value": "1"}, {"value": "吊弦"}, {"value": "第一行\n第二行|竖线"}],
                            ]
                        }
                    if (svc, sub) == ("aitable", "+base-get"):
                        able_calls += 1
                        return {"data": {"tables": [{"tableId": "t1", "tableName": "周报表"}]}}
                    if (svc, sub) == ("aitable", "table"):
                        return {
                            "data": {
                                "tables": [
                                    {
                                        "tableId": "t1",
                                        "fields": [
                                            {"fieldId": "f_name", "fieldName": "姓名", "type": "text"},
                                            {"fieldId": "f_body", "fieldName": "本周进展", "type": "text"},
                                        ],
                                    }
                                ]
                            }
                        }
                    if (svc, sub) == ("aitable", "record"):
                        if "--cursor" not in extra:
                            return {
                                "data": {
                                    "records": [{"recordId": "r1", "cells": {"f_name": "张三", "f_body": "完成 4C 刚性初版\n进入动调验证阶段"}}],
                                    "nextCursor": "cur2",
                                }
                            }
                        return {
                            "data": {
                                "records": [{"recordId": "r2", "cells": {"f_name": "李四", "f_body": "补充标注规范说明"}}],
                                "nextCursor": "",
                            }
                        }
                    raise AssertionError(f"Unexpected dws call: {svc} {sub} {extra}")

            runner = _TablesAndRetryRunner()

            # Pre-seed a legacy axls stub with identical updated_at to verify normal incremental sync upgrades it
            state_path = vdir / SYNC_STATE_FILENAME
            legacy_stub_rel = "算法能力表__n_axls.md"
            (cfg.sources_root / legacy_stub_rel).write_text(
                "---\ntitle: \"算法能力表\"\nsource_type: dingtalk_wiki_stub\nstub: true\n---\n\n# 算法能力表\n",
                encoding="utf-8",
            )
            state_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "profile": "c1:u1",
                        "source_type": "dingtalk_wiki",
                        "target_id": "ws_tbl",
                        "items": {
                            "n_axls": {
                                "rel_path": legacy_stub_rel,
                                "hash": "old",
                                "updated_at": "200",
                                "kind": "stub",
                                "status": "stub",
                                "reason": "一期暂不离线导出 axls 类型节点",
                            }
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # Sync 1 (force=False): upgrades legacy axls, fetches able, leaves transient adoc + permanent json as stubs
            rep1 = sync_dingtalk_wiki_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                workspace_id="ws_tbl",
                workspace_name="表格空间",
                vault_dir=vdir,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=False,
            )
            self.assertEqual(rep1["synced_count"], 2)  # axls + able
            self.assertEqual(rep1["stub_count"], 2)  # transient adoc + json
            self.assertEqual(sheet_calls, 1)
            self.assertEqual(able_calls, 1)

            st1 = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertTrue(st1["items"]["n_doc"]["retryable"])
            self.assertFalse(st1["items"]["n_json"]["retryable"])
            self.assertEqual(st1["items"]["n_axls"]["kind"], "axls")
            self.assertEqual(st1["items"]["n_able"]["kind"], "able")

            axls_txt = (cfg.sources_root / st1["items"]["n_axls"]["rel_path"]).read_text(encoding="utf-8")
            self.assertIn("source_type: dingtalk_sheet", axls_txt)
            self.assertIn("## 工作表：4C刚性", axls_txt)
            self.assertIn("第一行<br>第二行\\|竖线", axls_txt)
            self.assertNotIn("空表", axls_txt)

            able_txt = (cfg.sources_root / st1["items"]["n_able"]["rel_path"]).read_text(encoding="utf-8")
            self.assertIn("source_type: dingtalk_aitable", able_txt)
            self.assertIn("### 记录 1", able_txt)
            self.assertIn("**姓名**：张三", able_txt)
            self.assertIn("补充标注规范说明", able_txt)

            # Compiler plan MUST skip both transient adoc stub and permanent json stub
            plan1 = plan_compilation(vdir)
            uncomp1 = list(plan1["uncompiled_sources"])
            self.assertTrue(any("算法能力表" in s for s in uncomp1))
            self.assertTrue(any("周报汇总" in s for s in uncomp1))
            self.assertFalse(any("词表配置" in s for s in uncomp1))
            self.assertFalse(any("临时失败文档" in s for s in uncomp1))

            # Sync 2 (force=False): auto-retries transient adoc stub while skipping already-synced axls/able and json stub
            rep2 = sync_dingtalk_wiki_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                workspace_id="ws_tbl",
                workspace_name="表格空间",
                vault_dir=vdir,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=False,
            )
            self.assertEqual(doc_attempts, 2)
            self.assertEqual(sheet_calls, 1)
            self.assertEqual(able_calls, 1)
            self.assertEqual(rep2["synced_count"], 1)
            self.assertEqual(rep2["skipped_count"], 3)
            self.assertEqual(rep2["stub_count"], 1)

    def test_dlink_legacy_able_stub_upgrades_on_incremental_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_dlink_able"
            init_vault(vdir, layout="zh", name="快捷多维表升级测试库")
            cfg = VaultConfig.load(vdir)
            state_path = vdir / SYNC_STATE_FILENAME
            legacy_rel = "算法数据录入表__lnk1.md"
            (cfg.sources_root / legacy_rel).write_text(
                "---\ntitle: \"算法数据录入表\"\nsource_type: dingtalk_wiki_stub\nstub: true\n---\n\n# 算法数据录入表\n",
                encoding="utf-8",
            )
            state_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "profile": "c1:u1",
                        "source_type": "dingtalk_wiki",
                        "target_id": "ws_dl",
                        "items": {
                            "lnk1": {
                                "rel_path": legacy_rel,
                                "hash": "old",
                                "updated_at": "500",
                                "kind": "stub",
                                "status": "stub",
                                "reason": "一期暂不离线导出 able 类型节点",
                            }
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            class _DlinkAbleRunner:
                def run_json(self, svc: str, sub: str, args: list[str] | None = None, **_kw):
                    extra = args or []
                    if (svc, sub) == ("auth", "status"):
                        return {"authenticated": True, "token_valid": True}
                    if (svc, sub) == ("wiki", "+node-list"):
                        return {
                            "autoPageComplete": True,
                            "nodes": [
                                {
                                    "nodeId": "lnk1",
                                    "name": "算法数据录入表",
                                    "extension": "dlink",
                                    "updateTime": "500",
                                    "linkSourceInfo": {"nodeId": "real_base", "extension": "able"},
                                }
                            ],
                        }
                    if (svc, sub) == ("wiki", "+node-get"):
                        return {"data": {"nodeId": "real_base", "extension": "able", "name": "算法数据录入表"}}
                    if (svc, sub) == ("aitable", "+base-get"):
                        return {"data": {"tables": [{"tableId": "t1", "tableName": "数据录入"}]}}
                    if (svc, sub) == ("aitable", "table"):
                        return {
                            "data": {
                                "tables": [
                                    {"tableId": "t1", "fields": [{"fieldId": "f1", "fieldName": "线路", "type": "text"}]}
                                ]
                            }
                        }
                    if (svc, sub) == ("aitable", "record"):
                        return {"data": {"records": [{"recordId": "r1", "cells": {"f1": "郑州3号线"}}], "nextCursor": ""}}
                    raise AssertionError(f"Unexpected call: {svc} {sub} {extra}")

            rep = sync_dingtalk_wiki_to_vault(
                _DlinkAbleRunner(),  # type: ignore[arg-type]
                profile="c1:u1",
                workspace_id="ws_dl",
                workspace_name="快捷空间",
                vault_dir=vdir,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep["synced_count"], 1)
            self.assertEqual(rep["stub_count"], 0)
            st = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(st["items"]["lnk1"]["kind"], "able")
            self.assertEqual(st["items"]["lnk1"]["status"], "synced")
            txt = (cfg.sources_root / st["items"]["lnk1"]["rel_path"]).read_text(encoding="utf-8")
            self.assertIn("郑州3号线", txt)

    def test_extract_list_and_completeness_fail_closed(self) -> None:
        self.assertEqual(_extract_list_and_completeness([{"id": "1"}], ("items",)), ([{"id": "1"}], False))
        self.assertEqual(_extract_list_and_completeness({"items": [{"id": "1"}]}, ("items",)), ([{"id": "1"}], False))
        self.assertEqual(
            _extract_list_and_completeness(
                {"data": {"items": [{"id": "1"}], "complete": True}, "meta": {"pagination": {"nextCursor": "c2"}}},
                ("items",),
            ),
            ([{"id": "1"}], False),
        )
        self.assertEqual(
            _extract_list_and_completeness(
                {"complete": True, "data": {"items": [{"id": "1"}], "hasMore": True}},
                ("items",),
            ),
            ([{"id": "1"}], False),
        )
        self.assertEqual(
            _extract_list_and_completeness(
                {"complete": True, "data": {"items": [{"id": "1"}], "truncated": True}},
                ("items",),
            ),
            ([{"id": "1"}], False),
        )
        self.assertEqual(
            _extract_list_and_completeness(
                {"complete": True, "error": "partial_err", "items": [{"id": "1"}]},
                ("items",),
            ),
            ([{"id": "1"}], False),
        )
        self.assertEqual(
            _extract_list_and_completeness(
                {"ok": True, "data": {"items": [{"id": "1"}], "autoPageComplete": True}},
                ("items",),
            ),
            ([{"id": "1"}], True),
        )

    def test_redact_sensitive_text_targeted_and_idempotent(self) -> None:
        raw = (
            "api_key=sk-proj-1234567890abcdef123456\n"
            "Authorization: Bearer mysecrettokenvalue12345\n"
            "password: \"hunter2secret\"\n"
            "url=https://example.com/cb?access_token=tok_abcdef1234567890\n"
            "plain_b64=SGVsbG8gV29ybGQgdGhpcyBpcyBhIGJhc2U2NCBzdHJpbmc=\n"
        )
        red, count = redact_sensitive_text(raw)
        self.assertGreaterEqual(count, 4)
        self.assertNotIn("sk-proj-1234567890abcdef123456", red)
        self.assertNotIn("mysecrettokenvalue12345", red)
        self.assertNotIn("hunter2secret", red)
        self.assertNotIn("tok_abcdef1234567890", red)
        # Generic Base64 MUST remain untouched
        self.assertIn("SGVsbG8gV29ybGQgdGhpcyBpcyBhIGJhc2U2NCBzdHJpbmc=", red)
        # Idempotent
        red2, count2 = redact_sensitive_text(red)
        self.assertEqual(red2, red)
        self.assertEqual(count2, 0)

    def test_minutes_upgraded_layout_meta_todos_transcript_migration_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_min_up"
            init_vault(vdir, layout="zh", name="听记升级库")
            cfg = VaultConfig.load(vdir)

            # Seed legacy flat mirror file + state to test symlink-safe migration and window prune guard
            old_flat = cfg.sources_root / "项目评审会__task123456.md"
            old_flat.write_text("# Old flat\n", encoding="utf-8")
            outside_old = cfg.sources_root / "窗口外旧会议__old99999.md"
            outside_old.write_text("# Keep outside rolling window\n", encoding="utf-8")
            (vdir / SYNC_STATE_FILENAME).write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "profile": "c1:u1",
                        "source_type": "dingtalk_minutes",
                        "target_id": "all:days-30",
                        "items": {
                            "task1234567890": {
                                "rel_path": "项目评审会__task123456.md",
                                "hash": "old",
                                "updated_at": "100",
                                "kind": "minutes",
                                "status": "synced",
                            },
                            "old99999": {
                                "rel_path": "窗口外旧会议__old99999.md",
                                "hash": "old2",
                                "updated_at": "50",
                                "kind": "minutes",
                                "status": "synced",
                            },
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            long_transcript = "\n".join(
                f"[00:{(i // 60):02d}:{(i % 60):02d}] 张三：第 {i} 句讨论内容。" for i in range(1, 260)
            )
            todos_json = json.dumps(
                [{"content": "补齐联调文档", "owner": "张三", "deadline": "2026-12-25", "status": "待办"}],
                ensure_ascii=False,
            )
            basic_json = json.dumps({"会议时长": "45分钟", "hostName": "李四主持"}, ensure_ascii=False)

            class _UpgradedMinRunner:
                def __init__(self):
                    self.stage_attempts = 0

                def run_json(self, svc: str, sub: str, _args=None, **_kw):
                    if (svc, sub) == ("auth", "status"):
                        return {"authenticated": True, "token_valid": True}
                    return {
                        "items": [
                            {
                                "taskUuid": "task1234567890",
                                "title": "项目评审会",
                                "startTime": "2026-12-18 14:00:00",
                                "updatedAt": "2026-12-19 10:00:00",
                                "status": "ready",
                            }
                        ],
                        "complete": True,
                    }

                def run_in_stage_dir(self, svc, sub, args_builder, *, rel_output, **_kw):
                    self.stage_attempts += 1
                    if self.stage_attempts == 1:
                        raise DwsError("busy", category="api", reason="dws_busy", retryable=True)
                    args_builder(rel_output)
                    sdir = Path(tempfile.mkdtemp(prefix="min-up-"))
                    pack = sdir / "pack"
                    pack.mkdir(parents=True, exist_ok=True)
                    (pack / "basic.json").write_text(basic_json, encoding="utf-8")
                    (pack / "summary.md").write_text("确认版本 v2.3.0 上线。api_key=sk-proj-1234567890abcdef123456", encoding="utf-8")
                    (pack / "todos.json").write_text(todos_json, encoding="utf-8")
                    (pack / "transcript.md").write_text(long_transcript, encoding="utf-8")
                    return {"redactionCount": 0}, sdir, list(pack.iterdir())

            runner = _UpgradedMinRunner()
            # 1. Default sensitive=False -> secret stays verbatim; retries dws_busy; migrates legacy flat file; keeps outside_old
            rep = sync_dingtalk_minutes_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                scope="all",
                days=30,
                vault_name="算法部门听记空间",
                vault_dir=vdir,
                sensitive=False,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep["status"], "SUCCEEDED")
            self.assertTrue(rep["ok"])
            self.assertEqual(runner.stage_attempts, 2)
            self.assertEqual(rep["deleted_count"], 0)
            self.assertTrue(outside_old.is_file())
            self.assertFalse(old_flat.exists())

            new_rel = "minutes/2026-12/2026-12-18_项目评审会__task1234.md"
            new_file = cfg.sources_root / new_rel
            self.assertTrue(new_file.is_file())
            raw_md = new_file.read_text(encoding="utf-8")
            self.assertIn("sk-proj-1234567890abcdef123456", raw_md)
            self.assertIn("redaction_count: 0", raw_md)
            self.assertIn("## 会议基本信息", raw_md)
            self.assertIn("| 序号 | 行动项 | 负责人 | 截止时间 | 状态 |", raw_md)
            self.assertIn("补齐联调文档", raw_md)
            self.assertNotIn("<!--", raw_md)
            # Check inner YAML has exactly 5 keys and no colliding keys
            fm = raw_md.splitlines()[1:6]
            self.assertEqual(len(fm), 5)
            for forbidden in ("title:", "source:", "date:", "author:", "version:", "source_hash:", "converter:"):
                self.assertFalse(any(ln.startswith(forbidden) for ln in fm), f"Forbidden key {forbidden}")
            # Check transcript H3 sub-chunks <= 130 lines each
            t_part = raw_md.split("## 完整逐字稿", 1)[1]
            sections = [s for s in t_part.split("\n### ") if s.strip()]
            self.assertGreaterEqual(len(sections), 3)
            for sec in sections:
                self.assertLessEqual(len(sec.splitlines()) + 1, 130)

            # Check extract_doc_meta() in both bare and outer-wrapped states
            outer = (
                '---\nsource: "史料/minutes/x.md"\nsource_hash: "abc"\nconverted_at: "2026-12-21T10:00:00+08:00"\nconverter: "passthrough"\n---\n\n'
            )
            for candidate in (raw_md, outer + raw_md):
                meta = extract_doc_meta(candidate)
                self.assertIsNotNone(meta)
                assert meta is not None
                ft = meta["fields_text"]
                for k in ("Source=", "Published=", "Author=", "Standard="):
                    self.assertIn(k, ft, f"Missing {k} in {meta}")
                self.assertLessEqual(len(ft), 91)

            # 2. sensitive=True scrubs credentials
            rep_sens = sync_dingtalk_minutes_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                scope="all",
                days=30,
                vault_name="算法部门听记空间",
                vault_dir=vdir,
                force=True,
                sensitive=True,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep_sens["status"], "SUCCEEDED")
            sens_md = new_file.read_text(encoding="utf-8")
            self.assertNotIn("sk-proj-1234567890abcdef123456", sens_md)
            self.assertIn("[REDACTED:API_KEY]", sens_md)

            # 3. Epoch fence aborts without modifying file
            (vdir / "vault.json").write_text(
                json.dumps({**json.loads((vdir / "vault.json").read_text(encoding="utf-8")), "redaction_epoch": 2}),
                encoding="utf-8",
            )
            rep_abort = sync_dingtalk_minutes_to_vault(
                runner,  # type: ignore[arg-type]
                profile="c1:u1",
                scope="all",
                days=30,
                vault_dir=vdir,
                force=True,
                expected_redaction_epoch=1,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertFalse(rep_abort["ok"])
            self.assertTrue(rep_abort["aborted"])
            self.assertEqual(rep_abort["error_reason"], "redaction_epoch_changed")

    def test_minutes_all_failed_returns_failed_not_partial_saved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_min_fail"
            init_vault(vdir, layout="zh", name="全失败听记")

            class _FailExportRunner:
                def run_json(self, svc, sub, _args=None, **_kw):
                    if (svc, sub) == ("auth", "status"):
                        return {"authenticated": True, "token_valid": True}
                    return {"items": [{"taskUuid": "m1", "title": "会议1", "status": "ready"}], "complete": True}

                def run_in_stage_dir(self, *_a, **_kw):
                    raise DwsError("boom", category="api")

            rep = sync_dingtalk_minutes_to_vault(
                _FailExportRunner(),  # type: ignore[arg-type]
                profile="c1:u1",
                days=30,
                vault_dir=vdir,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep["status"], "FAILED")
            self.assertFalse(rep["ok"])

    def test_minutes_skip_prefers_updated_at_over_start_time(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_min_upd"
            init_vault(vdir, layout="zh", name="听记更新")
            exports = 0
            cur_updated = "2026-12-19 10:00:00"

            class _UpdRunner:
                def run_json(self, svc, sub, _args=None, **_kw):
                    if (svc, sub) == ("auth", "status"):
                        return {"authenticated": True, "token_valid": True}
                    return {
                        "items": [
                            {
                                "taskUuid": "mupd1234",
                                "title": "复盘",
                                "startTime": "2026-12-18 09:00:00",
                                "updatedAt": cur_updated,
                                "status": "ready",
                            }
                        ],
                        "complete": True,
                    }

                def run_in_stage_dir(self, *_a, **_kw):
                    nonlocal exports
                    exports += 1
                    sdir = Path(tempfile.mkdtemp(prefix="min-upd-"))
                    p = sdir / "summary.md"
                    p.write_text(f"export {exports}", encoding="utf-8")
                    return {}, sdir, [p]

            runner = _UpdRunner()
            r1 = sync_dingtalk_minutes_to_vault(runner, profile="c1:u1", days=30, vault_dir=vdir, request_interval=0, sleep_fn=lambda _s: None, skip_vault_index=True)  # type: ignore[arg-type]
            self.assertEqual(r1["synced_count"], 1)
            r2 = sync_dingtalk_minutes_to_vault(runner, profile="c1:u1", days=30, vault_dir=vdir, request_interval=0, sleep_fn=lambda _s: None, skip_vault_index=True)  # type: ignore[arg-type]
            self.assertEqual(r2["skipped_count"], 1)
            cur_updated = "2026-12-19 12:00:00"
            r3 = sync_dingtalk_minutes_to_vault(runner, profile="c1:u1", days=30, vault_dir=vdir, request_interval=0, sleep_fn=lambda _s: None, skip_vault_index=True)  # type: ignore[arg-type]
            self.assertEqual(r3["synced_count"], 1)
            self.assertEqual(exports, 2)

    def test_legacy_doc_file_routes_to_drive_download_and_cleans_stub(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "vault_doc_dl"
            init_vault(vdir, layout="zh", name="旧版Word测试")
            cfg = VaultConfig.load(vdir)
            nid = "OG9lyrgJPXnag1q0sLgxK4vPJzN67Mw4"
            old_stub_rel = f"安装方案__{nid[:10]}.md"
            old_stub_path = cfg.sources_root / old_stub_rel
            old_stub_path.write_text(
                "---\ntitle: \"安装方案\"\nsource_type: dingtalk_wiki_stub\nstub: true\n---\n\n# 安装方案\n",
                encoding="utf-8",
            )
            (vdir / SYNC_STATE_FILENAME).write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "profile": "c1:u1",
                        "source_type": "dingtalk_wiki",
                        "target_id": "ws_doc",
                        "items": {
                            nid: {
                                "rel_path": old_stub_rel,
                                "hash": "old",
                                "updated_at": "1731685255000",
                                "kind": "stub",
                                "status": "stub",
                                "reason": "读取在线文档失败: 当前节点不是钉钉在线文档（扩展名=adoc）。当前文档类型：doc。",
                                "retryable": True,
                            }
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            seen_calls: list[tuple[str, str, list[str]]] = []

            class _DocDownloadRunner:
                def run_json(self, svc, sub, args=None, **_kw):
                    extra = list(args or [])
                    seen_calls.append((svc, sub, extra))
                    if (svc, sub) == ("auth", "status"):
                        return {"authenticated": True, "token_valid": True}
                    if (svc, sub) == ("wiki", "+node-list"):
                        return {
                            "autoPageComplete": True,
                            "nodes": [
                                {
                                    "nodeId": nid,
                                    "name": "安装方案",
                                    "extension": "doc",
                                    "nodeType": "file",
                                    "updateTime": "1731685255000",
                                }
                            ],
                        }
                    if (svc, sub) == ("doc", "+fetch"):
                        raise AssertionError("Legacy .doc binary file must NOT call doc +fetch")
                    raise AssertionError(f"Unexpected run_json call: {svc} {sub} {extra}")

                def run_in_stage_dir(self, svc, sub, args_builder, *, rel_output, **_kw):
                    seen_calls.append((svc, sub, args_builder(rel_output)))
                    sdir = Path(tempfile.mkdtemp(prefix="doc-dl-"))
                    out_file = sdir / rel_output
                    out_file.parent.mkdir(parents=True, exist_ok=True)
                    out_file.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1mock-doc")
                    return {"ok": True}, sdir, [out_file]

            rep = sync_dingtalk_wiki_to_vault(
                _DocDownloadRunner(),  # type: ignore[arg-type]
                profile="c1:u1",
                workspace_id="ws_doc",
                workspace_name="旧版Word空间",
                vault_dir=vdir,
                request_interval=0,
                sleep_fn=lambda _s: None,
                skip_vault_index=True,
            )
            self.assertEqual(rep["status"], "SUCCEEDED")
            self.assertEqual(rep["synced_count"], 1)
            self.assertEqual(rep["stub_count"], 0)
            self.assertIn(("drive", "+download"), [(s, c) for s, c, _ in seen_calls])
            self.assertNotIn(("doc", "+fetch"), [(s, c) for s, c, _ in seen_calls])
            expected_doc = cfg.sources_root / f"安装方案__{nid[:10]}.doc"
            self.assertTrue(expected_doc.is_file())
            self.assertFalse(old_stub_path.exists())
            saved_state = json.loads((vdir / SYNC_STATE_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(saved_state["items"][nid]["kind"], "file")
            self.assertEqual(saved_state["items"][nid]["status"], "synced")
            self.assertEqual(saved_state["items"][nid]["rel_path"], expected_doc.name)


if __name__ == "__main__":
    unittest.main()
