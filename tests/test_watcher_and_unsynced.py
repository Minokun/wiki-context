"""Tests for lightweight unsynced source detection and zero-drop watcher resync state machine."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.console import ConsoleState, create_console_server  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import detect_unsynced_sources, sync_vault  # noqa: E402
from wiki_context.time_utils import iso_shanghai  # noqa: E402
from wiki_context.watcher import VaultWatcherManager  # noqa: E402


class TestDetectUnsyncedSources(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="wctx-unsynced-"))
        self.vault = self.root / "vault"
        init_vault(self.vault, layout="en", name="unsynced-test")

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_new_modified_touched_deleted_hidden_and_excluded(self) -> None:
        # Configure exclude_patterns
        vjson = self.vault / "vault.json"
        cfg_data = json.loads(vjson.read_text(encoding="utf-8"))
        cfg_data["exclude_patterns"] = ["secret/"]
        vjson.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")

        src_dir = self.vault / "sources"
        (src_dir / "doc1.md").write_text("# Doc 1\nInitial body.\n", encoding="utf-8")
        (src_dir / "doc2.md").write_text("# Doc 2\nWill be deleted.\n", encoding="utf-8")
        (src_dir / ".hidden.md").write_text("# Hidden file\n", encoding="utf-8")
        (src_dir / ".obsidian").mkdir()
        (src_dir / ".obsidian" / "note.md").write_text("# Obsidian internal\n", encoding="utf-8")
        (src_dir / "secret").mkdir()
        (src_dir / "secret" / "keys.md").write_text("# Secret\n", encoding="utf-8")
        (src_dir / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n")

        sync_vault(self.vault)

        # Manifest entries should persist source_size and source_mtime_ns
        manifest = json.loads((self.vault / "mirrors" / ".manifest.json").read_text(encoding="utf-8"))
        self.assertIn("source_size", manifest["doc1.md"])
        self.assertIn("source_mtime_ns", manifest["doc1.md"])

        # Right after sync: 0 unsynced (hidden/excluded/image ignored)
        res = detect_unsynced_sources(self.vault)
        self.assertEqual(res["unsynced_count"], 0)
        self.assertEqual(res["sample_paths"], [])

        # Touch doc1.md without changing content -> mtime_ns changes, hash matches -> still 0 unsynced
        st = (src_dir / "doc1.md").stat()
        os.utime(src_dir / "doc1.md", ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
        self.assertEqual(detect_unsynced_sources(self.vault)["unsynced_count"], 0)

        # Modify doc1.md even within the same second as sync -> caught via source_mtime_ns/source_size
        (src_dir / "doc1.md").write_text("# Doc 1\nUpdated content.\n", encoding="utf-8")
        # Add new file
        (src_dir / "doc3.md").write_text("# Doc 3\nNew file.\n", encoding="utf-8")
        # Delete doc2.md
        (src_dir / "doc2.md").unlink()

        res2 = detect_unsynced_sources(self.vault)
        self.assertEqual(res2["modified_count"], 1)
        self.assertEqual(res2["new_count"], 1)
        self.assertEqual(res2["deleted_count"], 1)
        self.assertEqual(res2["unsynced_count"], 3)
        self.assertEqual(res2["sample_paths"], ["doc1.md", "doc3.md", "doc2.md"])

        # Syncing prunes the deleted doc2.md (backing it up to .previous) and clears unsynced_count
        rep = sync_vault(self.vault)
        self.assertEqual(rep["pruned"], 1)
        self.assertEqual(detect_unsynced_sources(self.vault)["unsynced_count"], 0)
        manifest_after = json.loads((self.vault / "mirrors" / ".manifest.json").read_text(encoding="utf-8"))
        self.assertNotIn("doc2.md", manifest_after)
        self.assertFalse((self.vault / "mirrors" / "doc2.md.md").exists())
        self.assertTrue((self.vault / "mirrors" / ".previous" / "doc2.md.md").is_file())

    def test_legacy_manifest_without_mtime_ns(self) -> None:
        src_dir = self.vault / "sources"
        doc = src_dir / "legacy.md"
        doc.write_text("# Legacy\nBody.\n", encoding="utf-8")
        sync_vault(self.vault)

        manifest_p = self.vault / "mirrors" / ".manifest.json"
        manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
        manifest["legacy.md"].pop("source_size", None)
        manifest["legacy.md"].pop("source_mtime_ns", None)
        # Ensure mtime <= converted_at + 1.5
        future_iso = iso_shanghai()
        manifest["legacy.md"]["converted_at"] = future_iso
        manifest["legacy.md"]["source_mtime"] = future_iso
        manifest_p.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        # Unchanged file should skip sha256 hashing via timestamp fast-path
        with mock.patch("wiki_context.sync.sha256_file", side_effect=AssertionError("should not hash")):
            res_fresh = detect_unsynced_sources(self.vault)
        self.assertEqual(res_fresh["unsynced_count"], 0)

        # Now modify content and bump mtime past +1.5s -> detected as modified
        doc.write_text("# Legacy\nEdited body!\n", encoding="utf-8")
        st = doc.stat()
        os.utime(doc, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000_000))
        res_mod = detect_unsynced_sources(self.vault)
        self.assertEqual(res_mod["modified_count"], 1)
        self.assertEqual(res_mod["unsynced_count"], 1)
        self.assertEqual(res_mod["sample_paths"], ["legacy.md"])

    def test_offline_mount_not_marked_deleted(self) -> None:
        ext_mount = self.root / "ext-usb"
        ext_mount.mkdir()
        (ext_mount / "usb.md").write_text("# USB Doc\nContent.\n", encoding="utf-8")

        vjson = self.vault / "vault.json"
        cfg_data = json.loads(vjson.read_text(encoding="utf-8"))
        cfg_data["source_mounts"] = {"usb": str(ext_mount)}
        vjson.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")

        sync_vault(self.vault)
        self.assertEqual(detect_unsynced_sources(self.vault)["unsynced_count"], 0)

        # Simulate unmounted drive
        shutil.rmtree(ext_mount)
        res = detect_unsynced_sources(self.vault)
        self.assertEqual(res["deleted_count"], 0)
        self.assertEqual(res["unsynced_count"], 0)

    def test_empty_external_root_guard_preserves_mirrors_on_sync_and_detect(self) -> None:
        ext_src = self.root / "ext-sources"
        ext_src.mkdir()
        for i in range(5):
            (ext_src / f"note{i}.md").write_text(f"# Note {i}\nBody {i}.\n", encoding="utf-8")

        ext_vault = self.root / "ext-vault"
        init_vault(ext_vault, layout="en", name="ext-empty-guard")
        evjson = ext_vault / "vault.json"
        ecfg = json.loads(evjson.read_text(encoding="utf-8"))
        ecfg["sources_path"] = str(ext_src)
        evjson.write_text(json.dumps(ecfg, indent=2), encoding="utf-8")
        sync_vault(ext_vault)
        self.assertEqual(detect_unsynced_sources(ext_vault)["unsynced_count"], 0)

        # Delete all files in external sources_path -> mounted empty directory with >= 5 manifest entries
        for p in list(ext_src.iterdir()):
            p.unlink()

        res = detect_unsynced_sources(ext_vault)
        self.assertEqual(res["deleted_count"], 0)
        self.assertEqual(res["unsynced_count"], 0)

        rep = sync_vault(ext_vault)
        self.assertEqual(rep["pruned"], 0)
        self.assertIn("warning", rep)
        manifest = json.loads((ext_vault / "mirrors" / ".manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(len(manifest), 5)
        for i in range(5):
            self.assertTrue((ext_vault / "mirrors" / f"note{i}.md.md").is_file())

    def test_failed_extraction_does_not_loop_unsynced_until_modified(self) -> None:
        src_dir = self.vault / "sources"
        blank = src_dir / "blank.md"
        blank.write_text("   \n  \n", encoding="utf-8")

        rep1 = sync_vault(self.vault)
        self.assertEqual(rep1["failed"], 1)
        failed_doc = json.loads((self.vault / "mirrors" / ".failed.json").read_text(encoding="utf-8"))
        self.assertIn("blank.md", failed_doc)
        self.assertIn("source_size", failed_doc["blank.md"])
        self.assertIn("source_mtime_ns", failed_doc["blank.md"])
        self.assertIn("hash", failed_doc["blank.md"])

        # Unchanged failed file must not endlessly trigger unsynced badge
        self.assertEqual(detect_unsynced_sources(self.vault)["unsynced_count"], 0)

        # Editing the file with real content triggers unsynced detection and clears .failed.json after sync
        blank.write_text("# Filled\nNow usable content.\n", encoding="utf-8")
        res = detect_unsynced_sources(self.vault)
        self.assertEqual(res["unsynced_count"], 1)
        self.assertEqual(res["sample_paths"], ["blank.md"])

        rep2 = sync_vault(self.vault)
        self.assertEqual(rep2["converted"], 1)
        self.assertEqual(rep2["failed"], 0)
        self.assertFalse((self.vault / "mirrors" / ".failed.json").exists())
        self.assertEqual(detect_unsynced_sources(self.vault)["unsynced_count"], 0)

    def test_existing_policy_skipped_manifest_entry_not_pruned(self) -> None:
        src_dir = self.vault / "sources"
        doc_path = src_dir / "legacy_report.doc"
        doc_path.write_bytes(b"\xd0\xcf\x11\xe0legacy-doc-bytes")
        pic_path = src_dir / "diagram.png"
        pic_path.write_bytes(b"\x89PNG\r\n\x1a\nfake-png")

        # Simulate previously extracted .doc (e.g. external OCR) and explicit image in manifest
        sync_vault(self.vault, source="sources/diagram.png")
        from wiki_context.sync import sha256_file

        doc_mirror = self.vault / "mirrors" / "legacy_report.doc.md"
        doc_mirror.write_text("# Legacy Report\nConverted via OXR.\n", encoding="utf-8")
        manifest_p = self.vault / "mirrors" / ".manifest.json"
        manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
        manifest["legacy_report.doc"] = {
            "hash": sha256_file(doc_path),
            "converter": "MinerU 3.4.4",
            "converted_at": iso_shanghai(),
        }
        manifest_p.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        rep = sync_vault(self.vault)
        self.assertEqual(rep["pruned"], 0)
        self.assertEqual(rep["failed"], 0)
        manifest_after = json.loads(manifest_p.read_text(encoding="utf-8"))
        self.assertIn("legacy_report.doc", manifest_after)
        self.assertIn("diagram.png", manifest_after)
        self.assertTrue(doc_mirror.is_file())
        self.assertTrue((self.vault / "mirrors" / "diagram.png.md").is_file())
        self.assertEqual(detect_unsynced_sources(self.vault)["unsynced_count"], 0)


class TestWatcherResyncAndConsoleCache(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="wctx-resync-"))
        self.cfg_dir = self.root / "cfg"
        self.fake_home = self.root / "fake_home"
        self.fake_home.mkdir(parents=True)
        self.vault = self.root / "vault"
        init_vault(self.vault, layout="en", name="resync-vault")
        (self.vault / "sources" / "a.md").write_text("# A\nInitial.\n", encoding="utf-8")
        sync_vault(self.vault)
        self.state = ConsoleState(
            config_dir=self.cfg_dir,
            extra_vault_specs={"v1": self.vault},
            client_home=self.fake_home,
            enable_watcher=False,
        )

    def tearDown(self) -> None:
        self.state.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def test_watcher_default_debounce_is_5_seconds(self) -> None:
        wm = VaultWatcherManager(on_change=lambda _vid: None)
        self.assertEqual(wm.debounce_sec, 5.0)

    def test_list_vaults_detailed_unsynced_cache_and_invalidation(self) -> None:
        (self.vault / "sources" / "b.md").write_text("# B\nUnsynced.\n", encoding="utf-8")

        with mock.patch("wiki_context.console.detect_unsynced_sources", wraps=detect_unsynced_sources) as spy:
            vlist1 = self.state.list_vaults_detailed()
            vlist2 = self.state.list_vaults_detailed()
            self.assertEqual(spy.call_count, 1)
        self.assertEqual(vlist1[0]["unsynced_count"], 1)
        self.assertEqual(vlist1[0]["unsynced_sample"], ["b.md"])
        self.assertEqual(vlist2[0]["unsynced_count"], 1)

        # Sync invalidates cache immediately
        self.state.sync_registered_vault("v1")
        vlist3 = self.state.list_vaults_detailed()
        self.assertEqual(vlist3[0]["unsynced_count"], 0)
        self.assertEqual(vlist3[0]["unsynced_sample"], [])

    def test_wiki_echo_ignored_during_compile_and_cooldown(self) -> None:
        with self.state._job_lock:
            self.state._active_compile_jobs["v1"] = "job_cmp_fake"

        r1 = self.state.start_sync_job("v1", trigger="watcher", changed_scope="wiki")
        self.assertEqual(r1["status"], "skipped")
        self.assertEqual(r1["reason"], "wiki_echo")
        with self.state._job_lock:
            self.assertNotIn("v1", self.state._pending_watcher_resync)
            self.state._active_compile_jobs.pop("v1", None)
            self.state._compile_finished_ts["v1"] = time.monotonic()

        r2 = self.state.start_sync_job("v1", trigger="watcher", changed_scope="wiki")
        self.assertEqual(r2["status"], "skipped")
        self.assertEqual(r2["reason"], "wiki_echo")
        with self.state._job_lock:
            self.assertNotIn("v1", self.state._pending_watcher_resync)

    def test_compile_in_progress_queues_and_flushes_resync_on_success_and_failure(self) -> None:
        compile_gate = threading.Event()
        sync_calls: list[str] = []

        def fake_compile(*_args, **_kwargs):
            compile_gate.wait(timeout=3.0)
            return {"compiled_pages": ["x.md"], "refreshed_pages": [], "consolidated_notes": []}

        def fake_sync(vid: str, *, force: bool = False):
            sync_calls.append(vid)
            return {"vault_id": vid, "converted": 0, "index": {"noop": True}}

        with mock.patch.object(
            self.state,
            "_resolve_llm_runtime",
            return_value={
                "ready": True,
                "model": "m",
                "base_url": "https://api.example.com/v1",
                "api_key": "k",
                "protocol": "openai",
                "max_items_per_run": 10,
                "workers": 1,
                "max_tokens": 1024,
                "disable_thinking": False,
                "auto_compile_on_sync": False,
                "skip_csv": True,
                "project_rollup": True,
            },
        ), mock.patch("wiki_context.console.plan_compilation", return_value={
            "vault": "resync-vault",
            "uncompiled_sources": ["sources/a.md"],
            "stale_pages": [],
            "active_notes": [],
            "cluster_count": 0,
        }), mock.patch("wiki_context.console.compile_vault", side_effect=fake_compile), mock.patch.object(
            self.state, "sync_registered_vault", side_effect=fake_sync
        ):
            cjob = self.state.start_compile_job("v1", trigger="manual")
            self.assertEqual(cjob["status"], "running")

            # Source change arrives while compile is running -> queued_resync
            queued = self.state.start_sync_job("v1", trigger="watcher", changed_scope="source")
            self.assertEqual(queued["status"], "queued_resync")
            self.assertEqual(queued["reason"], "compile_in_progress")
            self.assertEqual(queued["job_id"], cjob["job_id"])

            compile_gate.set()
            # Wait for compile worker to finish and schedule 1.5s flush timer
            for _ in range(40):
                if self.state.get_job(cjob["job_id"])["status"] == "done":
                    break
                time.sleep(0.05)
            self.assertEqual(self.state.get_job(cjob["job_id"])["status"], "done")

            # Wait for 1.5s follow-up timer to fire and run fake_sync
            for _ in range(60):
                if sync_calls:
                    break
                time.sleep(0.05)
            self.assertEqual(sync_calls, ["v1"])

    def test_compile_failure_still_flushes_queued_resync(self) -> None:
        compile_gate = threading.Event()
        sync_calls: list[str] = []

        def failing_compile(*_args, **_kwargs):
            compile_gate.wait(timeout=3.0)
            raise RuntimeError("boom")

        def fake_sync(vid: str, *, force: bool = False):
            sync_calls.append(vid)
            return {"vault_id": vid, "converted": 0, "index": {"noop": True}}

        with mock.patch.object(
            self.state,
            "_resolve_llm_runtime",
            return_value={
                "ready": True,
                "model": "m",
                "base_url": "https://api.example.com/v1",
                "api_key": "k",
                "protocol": "openai",
                "max_items_per_run": 10,
                "workers": 1,
                "max_tokens": 1024,
                "disable_thinking": False,
                "auto_compile_on_sync": False,
                "skip_csv": True,
                "project_rollup": True,
            },
        ), mock.patch("wiki_context.console.plan_compilation", return_value={
            "vault": "resync-vault",
            "uncompiled_sources": ["sources/a.md"],
            "stale_pages": [],
            "active_notes": [],
            "cluster_count": 0,
        }), mock.patch("wiki_context.console.compile_vault", side_effect=failing_compile), mock.patch.object(
            self.state, "sync_registered_vault", side_effect=fake_sync
        ):
            cjob = self.state.start_compile_job("v1", trigger="manual")
            queued = self.state.start_sync_job("v1", trigger="watcher", changed_scope="source")
            self.assertEqual(queued["status"], "queued_resync")

            compile_gate.set()
            for _ in range(40):
                if self.state.get_job(cjob["job_id"])["status"] == "failed":
                    break
                time.sleep(0.05)
            self.assertEqual(self.state.get_job(cjob["job_id"])["status"], "failed")

            for _ in range(60):
                if sync_calls:
                    break
                time.sleep(0.05)
            self.assertEqual(sync_calls, ["v1"])

    def test_cooldown_queues_single_timer_and_close_cancels_timers(self) -> None:
        sync_calls: list[str] = []
        with self.state._job_lock:
            # Pretend compile finished 7.7s ago -> remaining cooldown ~0.3s
            self.state._compile_finished_ts["v1"] = time.monotonic() - 7.7

        with mock.patch.object(
            self.state,
            "sync_registered_vault",
            side_effect=lambda vid, force=False: sync_calls.append(vid) or {"vault_id": vid, "converted": 0},
        ), mock.patch.object(
            self.state,
            "_resolve_llm_runtime",
            return_value={"ready": False, "auto_compile_on_sync": False},
        ):
            r1 = self.state.start_sync_job("v1", trigger="watcher", changed_scope="source")
            r2 = self.state.start_sync_job("v1", trigger="watcher", changed_scope="source")
            self.assertEqual(r1["status"], "queued_resync")
            self.assertEqual(r1["reason"], "compile_cooldown")
            self.assertEqual(r2["status"], "queued_resync")
            with self.state._job_lock:
                self.assertEqual(len(self.state._cooldown_timers), 1)

            # Wait ~0.6s for timer (0.3 + 0.25) to flush once
            for _ in range(40):
                if sync_calls:
                    break
                time.sleep(0.05)
            self.assertEqual(sync_calls, ["v1"])

        # Now verify close() cancels active cooldown timers cleanly
        with self.state._job_lock:
            self.state._compile_finished_ts["v1"] = time.monotonic()
        r3 = self.state.start_sync_job("v1", trigger="watcher", changed_scope="source")
        self.assertEqual(r3["status"], "queued_resync")
        with self.state._job_lock:
            timer_obj = self.state._cooldown_timers.get("v1")
            self.assertIsNotNone(timer_obj)
        self.state.close()
        with self.state._job_lock:
            self.assertEqual(self.state._cooldown_timers, {})
        self.assertTrue(timer_obj.finished.is_set())

    def test_noop_watcher_sync_skips_redundant_compile_and_sync_in_progress_resyncs(self) -> None:
        sync_gate = threading.Event()
        sync_count = 0

        def slow_then_noop_sync(vid: str, *, force: bool = False):
            nonlocal sync_count
            sync_count += 1
            if sync_count == 1:
                sync_gate.wait(timeout=3.0)
            return {"vault_id": vid, "converted": 0, "purged_mirrors": 0, "index": {"noop": True}}

        with mock.patch.object(
            self.state, "sync_registered_vault", side_effect=slow_then_noop_sync
        ), mock.patch.object(
            self.state,
            "_resolve_llm_runtime",
            return_value={
                "ready": True,
                "auto_compile_on_sync": True,
                "skip_csv": True,
                "project_rollup": True,
            },
        ), mock.patch.object(
            self.state, "start_compile_job"
        ) as spy_compile, mock.patch(
            "wiki_context.console.plan_compilation",
            return_value={"uncompiled_sources": [], "stale_pages": [], "active_notes": []},
        ):
            job1 = self.state.start_sync_job("v1", trigger="watcher", changed_scope="source")
            self.assertEqual(job1["status"], "running")

            # Another source edit arrives while sync is in progress
            queued = self.state.start_sync_job("v1", trigger="watcher", changed_scope="source")
            self.assertEqual(queued["status"], "queued_resync")
            self.assertEqual(queued["reason"], "sync_in_progress")

            sync_gate.set()
            for _ in range(40):
                if sync_count >= 2 and not self.state._active_sync_jobs:
                    break
                time.sleep(0.05)
            self.assertEqual(sync_count, 2)
            spy_compile.assert_not_called()

    def test_http_sync_endpoint_passes_changed_scope(self) -> None:
        srv = create_console_server(
            state=self.state,
            host="127.0.0.1",
            port=0,
            admin_token="test-tok",
        )
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with self.state._job_lock:
                self.state._compile_finished_ts["v1"] = time.monotonic()
            port = srv.server_address[1]
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/vaults/sync",
                data=json.dumps({
                    "vault_id": "v1",
                    "async": True,
                    "trigger": "watcher",
                    "changed_scope": "wiki",
                }).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "X-WCTX-Admin-Token": "test-tok",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 202)
                body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(body["status"], "skipped")
            self.assertEqual(body["reason"], "wiki_echo")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
