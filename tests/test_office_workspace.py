"""Tests for SessionWorkspaceManager (persistent & ephemeral workspaces, CAS, diff/rollback, sandbox)."""

from __future__ import annotations

import io
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.assistant_tools import EvidencePool  # noqa: E402
from wiki_context.workspace import (  # noqa: E402
    SessionWorkspaceManager,
    WorkspaceConflictError,
    WorkspaceSecurityError,
    ZipBombError,
)


def _make_zip_bomb_bytes(uncompressed_size: int) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", b"0" * uncompressed_size)
    return buf.getvalue()


class TestSessionWorkspaceManager(unittest.TestCase):
    def test_persistent_workspace_layout_cas_hunks_rollback_and_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws_root = Path(td) / "workspaces"
            mgr = SessionWorkspaceManager(workspaces_root=ws_root, register_atexit=False)

            info = mgr.open_workspace("conv-alpha-01")
            self.assertEqual(info["rev"], 0)
            ws_dir = Path(info["path"])
            self.assertTrue((ws_dir / "doc.ir.json").is_file())
            self.assertTrue((ws_dir / "snapshots" / "rev_0.json").is_file())
            for sub in ("snapshots", "artifacts", "previews", "sandbox"):
                self.assertTrue((ws_dir / sub).is_dir())

            # Write rev 1 with stable block_ids
            r1 = mgr.write_ir(
                "conv-alpha-01",
                base_rev=0,
                title="技术方案",
                blocks=[
                    {"block_id": "b1", "type": "heading", "level": 1, "text": "背景"},
                    {"block_id": "b2", "type": "paragraph", "text": "初始方案描述。"},
                ],
            )
            self.assertEqual(r1["rev"], 1)
            self.assertTrue((ws_dir / "snapshots" / "rev_1.json").is_file())

            # Stale base_rev raises WorkspaceConflictError with latest rev
            with self.assertRaises(WorkspaceConflictError) as ctx:
                mgr.write_ir("conv-alpha-01", base_rev=0, blocks=[{"block_id": "b1", "type": "paragraph", "text": "stale"}])
            self.assertEqual(ctx.exception.expected_rev, 0)
            self.assertEqual(ctx.exception.actual_rev, 1)
            self.assertEqual(ctx.exception.latest_rev, 1)

            # Generate & stage block-level diff hunks (1 replace + 1 insert)
            proposed = [
                {"block_id": "b1", "type": "heading", "level": 1, "text": "背景"},
                {"block_id": "b2", "type": "paragraph", "text": "优化后的方案描述。"},
                {"block_id": "b3", "type": "paragraph", "text": "新增风险评估章节。"},
            ]
            staged = mgr.stage_diff_hunks("conv-alpha-01", base_rev=1, proposed_blocks=proposed)
            self.assertEqual(staged["rev"], 2)
            hunks = staged["pending_hunks"]
            self.assertEqual(len(hunks), 2)
            ops_by_bid = {h["block_id"]: h for h in hunks}
            self.assertEqual(ops_by_bid["b2"]["op"], "replace")
            self.assertEqual(ops_by_bid["b3"]["op"], "insert")

            # Accept b2 hunk, reject b3 hunk
            after_accept = mgr.accept_hunk("conv-alpha-01", ops_by_bid["b2"]["hunk_id"], base_rev=2)
            self.assertEqual(after_accept["rev"], 3)
            self.assertEqual([b["text"] for b in after_accept["blocks"]], ["背景", "优化后的方案描述。"])
            self.assertEqual(len(after_accept["pending_hunks"]), 1)

            after_reject = mgr.reject_hunk("conv-alpha-01", ops_by_bid["b3"]["hunk_id"], base_rev=3)
            self.assertEqual(after_reject["rev"], 4)
            self.assertEqual([b["block_id"] for b in after_reject["blocks"]], ["b1", "b2"])
            self.assertEqual(after_reject["pending_hunks"], [])

            # Rollback to rev 1
            rolled = mgr.rollback("conv-alpha-01", target_rev=1, base_rev=4)
            self.assertEqual(rolled["rev"], 5)
            self.assertEqual(rolled["restored_from_rev"], 1)
            self.assertEqual(rolled["blocks"][1]["text"], "初始方案描述。")

            # EvidencePool serialization & hydration
            pool = EvidencePool()
            pool.add_read_result(
                vault_id="v1",
                vault_name="工程库",
                source="sources/spec.md",
                line_start=10,
                line_end=20,
                page_num=None,
                text="吞吐量指标 5000 RPS",
            )
            ep_path = mgr.save_evidence_pool("conv-alpha-01", pool)
            self.assertTrue(ep_path.is_file())
            hydrated_pool = mgr.load_evidence_pool("conv-alpha-01", pool_cls=EvidencePool)
            cits, _ = hydrated_pool.snapshot()
            self.assertEqual(len(cits), 1)
            self.assertEqual(cits[0]["source"], "sources/spec.md")
            self.assertIn("5000 RPS", cits[0]["snippet"])

            # Artifact storage
            art_path = mgr.save_artifact("conv-alpha-01", aid="report-1", ext="docx", data=b"PK\x03\x04dummy", rev=5)
            self.assertEqual(art_path.name, "report-1.docx")
            self.assertEqual(mgr.get_artifact_path("conv-alpha-01", "report-1"), art_path)

    def test_concurrent_cas_writers_serialized_by_rlock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr = SessionWorkspaceManager(workspaces_root=Path(td) / "ws", register_atexit=False)
            mgr.open_workspace("conv-race")

            wins = 0
            conflicts = 0
            lock = threading.Lock()
            barrier = threading.Barrier(4)

            def _worker(idx: int) -> None:
                nonlocal wins, conflicts
                barrier.wait()
                try:
                    mgr.write_ir(
                        "conv-race",
                        base_rev=0,
                        blocks=[{"block_id": "b1", "type": "paragraph", "text": f"writer-{idx}"}],
                    )
                    with lock:
                        wins += 1
                except WorkspaceConflictError as exc:
                    with lock:
                        conflicts += 1
                    self.assertEqual(exc.latest_rev, 1)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(wins, 1)
            self.assertEqual(conflicts, 3)

    def test_ephemeral_workspace_lifecycle_switch_idle_and_atexit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mgr = SessionWorkspaceManager(
                workspaces_root=Path(td) / "ws",
                idle_timeout_sec=1800.0,
                register_atexit=False,
            )
            eph1 = mgr.create_ephemeral_workspace("incog-1")
            eph1_dir = mgr.get_workspace_dir(eph1)
            self.assertTrue(eph1_dir.is_dir())
            self.assertIn("wctx-incog-", eph1_dir.name)

            # Writing a turn does NOT delete ephemeral workspace
            r1 = mgr.write_ir(eph1, base_rev=0, blocks=[{"block_id": "b1", "type": "paragraph", "text": "secret"}])
            self.assertEqual(r1["rev"], 1)
            mgr.touch_ephemeral(eph1)
            self.assertTrue(eph1_dir.is_dir())

            # Idle check before 30 min does NOT delete it
            now_t = time.monotonic()
            self.assertEqual(mgr.cleanup_idle_ephemeral(now=now_t + 60.0), [])
            self.assertTrue(eph1_dir.is_dir())

            # Switching away from eph1 cleans it up
            mgr.switch_workspace(eph1, "conv-normal")
            self.assertFalse(eph1_dir.exists())

            # 30-minute idle expiration cleans up another ephemeral workspace
            eph2 = mgr.create_ephemeral_workspace("incog-2")
            eph2_dir = mgr.get_workspace_dir(eph2)
            self.assertTrue(eph2_dir.is_dir())
            cleaned = mgr.cleanup_idle_ephemeral(now=time.monotonic() + 1805.0)
            self.assertEqual(cleaned, [eph2])
            self.assertFalse(eph2_dir.exists())

            # Explicit close & cleanup_all_ephemeral (atexit path)
            eph3 = mgr.create_ephemeral_workspace("incog-3")
            eph3_dir = mgr.get_workspace_dir(eph3)
            self.assertTrue(eph3_dir.is_dir())
            self.assertEqual(mgr.cleanup_all_ephemeral(), [eph3])
            self.assertFalse(eph3_dir.exists())

    def test_default_workspaces_root_uses_wctx_home(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home_dir = Path(td).resolve()
            with unittest.mock.patch.dict(os.environ, {"WCTX_HOME": str(home_dir)}):
                mgr = SessionWorkspaceManager(register_atexit=False)
                info = mgr.open_workspace("conv-default")
                self.assertEqual(Path(info["path"]), home_dir / "workspaces" / "conv-default")

    def test_copy_source_to_sandbox_security_and_save_to_wiki_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            mgr = SessionWorkspaceManager(workspaces_root=root / "ws", register_atexit=False)
            mgr.open_workspace("conv-sec")

            src_dir = root / "sources"
            src_dir.mkdir()
            good_docx = src_dir / "valid.docx"
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("word/document.xml", b"<w:document/>")
            good_docx.write_bytes(buf.getvalue())

            # Normal copy succeeds without touching src_dir
            before_files = sorted(p.name for p in src_dir.iterdir())
            sandbox_copy = mgr.copy_source_to_sandbox("conv-sec", good_docx, allowed_roots=[src_dir])
            self.assertTrue(sandbox_copy.is_file())
            self.assertEqual(sandbox_copy.read_bytes(), good_docx.read_bytes())
            self.assertEqual(sorted(p.name for p in src_dir.iterdir()), before_files)

            # Symlink rejected via O_NOFOLLOW
            if hasattr(os, "symlink"):
                sym = src_dir / "link.docx"
                sym.symlink_to(good_docx)
                with self.assertRaises(WorkspaceSecurityError):
                    mgr.copy_source_to_sandbox("conv-sec", sym, allowed_roots=[src_dir])

            # 64 MiB Zip-bomb rejected
            bomb = src_dir / "bomb.xlsx"
            bomb.write_bytes(_make_zip_bomb_bytes(65 * 1024 * 1024))
            with self.assertRaises(ZipBombError):
                mgr.copy_source_to_sandbox("conv-sec", bomb, allowed_roots=[src_dir])

            # save_to_wiki_root strictly enforces local wiki_root containment
            wiki_root = root / "vault" / "wiki"
            wiki_root.mkdir(parents=True)
            saved = mgr.save_to_wiki_root(
                "conv-sec",
                wiki_root=wiki_root,
                relative_path="reports/summary.md",
                content="# Summary\nOK\n",
            )
            self.assertTrue(saved.is_file())
            self.assertEqual(saved.read_text(encoding="utf-8"), "# Summary\nOK\n")

            # Reject path traversal, remote URI, and sources/ directory
            with self.assertRaises(WorkspaceSecurityError):
                mgr.save_to_wiki_root("conv-sec", wiki_root=wiki_root, relative_path="../escape.md", content="x")
            with self.assertRaises(WorkspaceSecurityError):
                mgr.save_to_wiki_root("conv-sec", wiki_root="https://example.com/wiki", relative_path="a.md", content="x")
            with self.assertRaises(WorkspaceSecurityError):
                mgr.save_to_wiki_root("conv-sec", wiki_root=src_dir, relative_path="a.md", content="x")


if __name__ == "__main__":
    unittest.main()
