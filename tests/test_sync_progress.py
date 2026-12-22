"""Tests for full-pipeline sync progress events (scanning, checking, extracting, rebuilding_index)."""

from __future__ import annotations

import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.console import ConsoleState  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


class TestSyncProgressPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="wctx-sync-progress-"))
        self.cfg_dir = self.root / "cfg"
        self.vault = self.root / "vault"
        init_vault(self.vault, layout="zh", name="progress-test")
        src = self.vault / "史料"
        (src / "市场部").mkdir(parents=True, exist_ok=True)
        (src / "showdoc").mkdir(parents=True, exist_ok=True)
        (src / "钉钉日志").mkdir(parents=True, exist_ok=True)
        (src / "市场部" / "doc1.md").write_text("# 投标说明\n内容一。\n", encoding="utf-8")
        (src / "showdoc" / "doc2.md").write_text("# 接口文档\n内容二。\n", encoding="utf-8")
        (src / "钉钉日志" / "report.csv").write_text("日期,内容\n2026-12-22,日志\n", encoding="utf-8")

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_full_sync_emits_all_phases_in_order(self) -> None:
        events: list[dict] = []
        rep = sync_vault(self.vault, on_progress=lambda ev: events.append(dict(ev)))
        self.assertEqual(rep["scanned"], 3)
        self.assertEqual(rep["converted"], 3)

        phases_seen: list[str] = []
        for ev in events:
            p = ev.get("phase")
            if not phases_seen or phases_seen[-1] != p:
                phases_seen.append(p)
        self.assertEqual(phases_seen, ["scanning", "checking", "extracting", "rebuilding_index"])

        scan_events = [e for e in events if e["phase"] == "scanning"]
        self.assertTrue(any(e["done"] >= 1 for e in scan_events))
        self.assertTrue(any("市场部" in e.get("current", "") or "showdoc" in e.get("current", "") for e in scan_events))

        check_events = [e for e in events if e["phase"] == "checking"]
        self.assertTrue(any(e["total"] == 3 and e["done"] == 3 for e in check_events))

        extract_events = [e for e in events if e["phase"] == "extracting"]
        self.assertTrue(any(e["total"] == 3 and e["done"] == 3 for e in extract_events))

        idx_events = [e for e in events if e["phase"] == "rebuilding_index"]
        self.assertTrue(any(e["total"] >= 1 for e in idx_events))
        self.assertTrue(any("全文检索库" in e.get("current", "") for e in idx_events))

    def test_incremental_noop_sync_still_reports_scanning_and_checking(self) -> None:
        sync_vault(self.vault)
        events: list[dict] = []
        rep = sync_vault(self.vault, on_progress=lambda ev: events.append(dict(ev)))
        self.assertEqual(rep["scanned"], 3)
        self.assertEqual(rep["converted"], 0)
        self.assertEqual(rep["up_to_date"], 3)

        phases = {e["phase"] for e in events}
        self.assertIn("scanning", phases)
        self.assertIn("checking", phases)
        self.assertNotIn("extracting", phases)

        check_events = [e for e in events if e["phase"] == "checking"]
        self.assertTrue(any(e["total"] == 3 and e["done"] == 3 for e in check_events))

    def test_console_start_sync_job_preserves_started_at_and_tracks_progress(self) -> None:
        state = ConsoleState(
            config_dir=self.cfg_dir,
            extra_vault_specs={"prog": self.vault},
            client_home=self.root / "home",
            enable_watcher=False,
        )
        try:
            job = state.start_sync_job("prog", force=False, trigger="manual")
            started_at = job["started_at"]
            self.assertTrue(started_at)

            deadline = time.monotonic() + 15.0
            final = job
            seen_phases: set[str] = set()
            while time.monotonic() < deadline:
                cur = state.get_job(job["job_id"])
                self.assertEqual(cur["started_at"], started_at)
                prog = cur.get("progress") or {}
                if prog.get("phase"):
                    seen_phases.add(str(prog["phase"]))
                final = cur
                if cur["status"] != "running":
                    break
                time.sleep(0.05)

            self.assertEqual(final["status"], "done")
            self.assertEqual(final["started_at"], started_at)
            self.assertTrue(final["finished_at"])
            self.assertTrue(seen_phases)
        finally:
            state.close()


if __name__ == "__main__":
    unittest.main()
