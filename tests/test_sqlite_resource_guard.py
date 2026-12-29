"""Isolated 3-channel SQLite resource guard tests & dual self-proof counter-examples."""

from __future__ import annotations

import gc
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import warnings
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from wiki_context.indexer import rebuild_index  # noqa: E402
from wiki_context.mcp_server import KBService  # noqa: E402
from wiki_context.memory import MemoryEngine  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.search import BM25Index, IndexUnavailableError  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402
from wiki_context.telemetry import TelemetryStore  # noqa: E402

TELEMETRY_THREAD_NAME = "wctx-telemetry-writer"


def _telemetry_thread_idents() -> set[int]:
    return {
        t.ident
        for t in threading.enumerate()
        if t.name == TELEMETRY_THREAD_NAME and t.ident is not None
    }


@contextmanager
def _capture_three_channels() -> Iterator[dict[str, list]]:
    """Locally capture ResourceWarning (A), sys.unraisablehook (B), and thread leaks (C)."""
    gc.collect()
    gc.collect()
    before_threads = _telemetry_thread_idents()
    unraisables: list[str] = []
    rw_records: list[warnings.WarningMessage] = []
    leaked_threads: list[int] = []
    orig_hook = sys.unraisablehook

    def _hook(args: sys.UnraisableHookArgs) -> None:
        exc_repr = repr(args.exc_value) if args.exc_value is not None else str(args.exc_type)
        unraisables.append(f"{args.err_msg or 'Exception ignored'}: {exc_repr}")
        orig_hook(args)

    state = {
        "rw": rw_records,
        "unraisable": unraisables,
        "leaked_threads": leaked_threads,
    }
    sys.unraisablehook = _hook
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            try:
                yield state
            finally:
                gc.collect()
                gc.collect()
                rw_records.extend(w for w in caught if issubclass(w.category, ResourceWarning))
        after_threads = _telemetry_thread_idents()
        leaked_threads.extend(sorted(after_threads - before_threads))
    finally:
        sys.unraisablehook = orig_hook


class SQLiteResourceGuardTests(unittest.TestCase):
    @unittest.skipIf(sys.version_info < (3, 13), "CPython < 3.13 does not emit ResourceWarning for unclosed sqlite3.Connection")
    def test_counter_example_unclosed_sqlite_connect_detected(self) -> None:
        """Self-proof #1: deliberately leaking sqlite3.connect must be caught by Channel A/B."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=(os.name == "nt")) as td:
            db_path = Path(td) / "leak.sqlite"

            def _leak_connection() -> None:
                con = sqlite3.connect(str(db_path))
                con.execute("CREATE TABLE IF NOT EXISTS t (x INTEGER)")
                con.commit()
                # Deliberately drop `con` without calling `con.close()`.

            with _capture_three_channels() as cap:
                _leak_connection()

            sqlite_rw = [
                str(w.message)
                for w in cap["rw"]
                if "sqlite" in str(w.message).lower() or "unclosed database" in str(w.message).lower()
            ]
            self.assertTrue(
                sqlite_rw or cap["unraisable"],
                f"Expected ResourceWarning or unraisable for unclosed sqlite3.connect, got {cap}",
            )

    def test_counter_example_unclosed_async_telemetry_thread_detected(self) -> None:
        """Self-proof #2: deliberately leaking TelemetryStore(async_writer=True) must be caught by Channel C."""
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "tel-leak.sqlite"
            leaked_store = None
            try:
                with _capture_three_channels() as cap:
                    leaked_store = TelemetryStore(db_path=db_path, async_writer=True, enabled=True)
                    leaked_store.record({"client": "test", "tool": "wiki_context", "query": "leak"})
                    leaked_store.flush(timeout=1.0)
                    # Deliberately omit `leaked_store.close()` before channel snapshot.

                self.assertTrue(
                    cap["leaked_threads"],
                    f"Expected Channel C to catch leaked {TELEMETRY_THREAD_NAME} thread",
                )
            finally:
                if leaked_store is not None:
                    leaked_store.close()

    def test_memory_engine_lifecycle_zero_leaks(self) -> None:
        """MemoryEngine has no persistent connection and must leak zero handles without a dummy close()."""
        self.assertFalse(hasattr(MemoryEngine, "close"))
        with tempfile.TemporaryDirectory() as td:
            mem_root = Path(td) / "memory"
            with _capture_three_channels() as cap:
                eng = MemoryEngine(mem_root)
                note, _ = eng.save(
                    "SQLite connections must always be closed cleanly.",
                    kind="rule",
                    scope="project",
                    project=str(Path(td) / "proj"),
                    triggers=["sqlite", "handle leak"],
                )
                recalled = eng.recall("sqlite handle", project=str(Path(td) / "proj"), limit=5)
                self.assertTrue(any(n.note_id == note.note_id for n, _ in recalled))
                eng.update_note(note.note_id, text="Updated SQLite handle rule.")
                eng.rebuild_index()
                self.assertTrue(eng.delete_note(note.note_id))
                del eng

        self.assertEqual(cap["rw"], [])
        self.assertEqual(cap["unraisable"], [])
        self.assertEqual(cap["leaked_threads"], [])

    def test_telemetry_store_sync_and_async_lifecycle_zero_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_sync = Path(td) / "sync.sqlite"
            db_async = Path(td) / "async.sqlite"
            with _capture_three_channels() as cap:
                with TelemetryStore(db_path=db_sync, async_writer=False, enabled=True) as sync_store:
                    sync_store.record({"client": "c1", "tool": "wiki_context", "query": "q1"})
                    sync_store.record_ip_activity(ip="127.0.0.1", status="allowed", uid="u1")
                    self.assertEqual(sync_store.stats(hours=1)["total_calls"], 1)
                    self.assertEqual(len(sync_store.list_ip_clients()), 1)
                    self.assertTrue(sync_store.delete_ip_client("127.0.0.1"))
                    self.assertEqual(sync_store.clear(), 1)

                with TelemetryStore(db_path=db_async, async_writer=True, enabled=True) as async_store:
                    async_store.record({"client": "c2", "tool": "wiki_read", "query": "q2"})
                    async_store.flush(timeout=1.5)
                    self.assertEqual(async_store.latest_id(), 1)
                    self.assertEqual(len(async_store.tail_after(0)), 1)

        self.assertEqual(cap["rw"], [])
        self.assertEqual(cap["unraisable"], [])
        self.assertEqual(cap["leaked_threads"], [])

    def test_bm25_borrow_con_close_and_wait_borrowed_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "vault"
            init_vault(vault)
            (vault / "sources" / "doc.md").write_text(
                "# Connection Pool\n\nClose idle connections cleanly without interrupting active queries.\n",
                encoding="utf-8",
            )
            sync_vault(vault)

            with _capture_three_channels() as cap:
                idx = BM25Index(vault, backend="sqlite")
                entered = threading.Event()
                release = threading.Event()
                errs: list[BaseException] = []

                def _active_reader() -> None:
                    try:
                        with idx._borrow_con() as con:
                            entered.set()
                            self.assertTrue(release.wait(timeout=2.0))
                            rows = con.execute("SELECT COUNT(*) FROM units").fetchone()
                            self.assertGreaterEqual(int(rows[0]), 1)
                    except BaseException as exc:  # pragma: no cover
                        errs.append(exc)

                t = threading.Thread(target=_active_reader)
                t.start()
                self.assertTrue(entered.wait(timeout=2.0))

                # Calling close() while a connection is borrowed drains idle connections only
                # and keeps the borrowed handle usable until returned.
                idx.close()
                self.assertFalse(idx.wait_borrowed(timeout=0.02))
                with self.assertRaises(IndexUnavailableError):
                    with idx._borrow_con():
                        pass

                release.set()
                t.join(timeout=2.0)
                self.assertFalse(errs, errs)
                self.assertTrue(idx.wait_borrowed(timeout=0.5))
                self.assertEqual(len(idx._all_cons), 0)
                self.assertEqual(len(idx._borrowed_cons), 0)

        self.assertEqual(cap["rw"], [])
        self.assertEqual(cap["unraisable"], [])
        self.assertEqual(cap["leaked_threads"], [])

    def test_kb_service_hot_reload_and_close_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "svc-vault"
            init_vault(vault)
            (vault / "sources" / "a.md").write_text(
                "# Alpha\n\nAlpha keeps connection accounting deterministic.\n",
                encoding="utf-8",
            )
            sync_vault(vault)
            tel_db = Path(td) / "tel.sqlite"

            with _capture_three_channels() as cap:
                tel = TelemetryStore(db_path=tel_db, async_writer=True, enabled=True)
                with KBService(vault, telemetry=tel, owns_telemetry=True) as svc:
                    res = svc.tool_search({"query": "deterministic accounting", "k": 3})
                    self.assertTrue(res.get("hits"))

                    # Trigger hot-swap retirement and immediate expiry
                    (vault / "sources" / "b.md").write_text(
                        "# Beta\n\nBeta tests hot snapshot retirement without blocking hot path.\n",
                        encoding="utf-8",
                    )
                    rebuild_index(vault)
                    svc._get_snapshot()
                    with svc._snap_lock:
                        svc._retired = [(0.0, s) for _, s in svc._retired]

                    # Hot path _get_snapshot() must close retired index without calling wait_borrowed
                    with mock.patch.object(
                        BM25Index, "wait_borrowed", side_effect=AssertionError("wait_borrowed forbidden on hot path")
                    ):
                        svc._get_snapshot()

        self.assertEqual(cap["rw"], [])
        self.assertEqual(cap["unraisable"], [])
        self.assertEqual(cap["leaked_threads"], [])


if __name__ == "__main__":
    unittest.main()
