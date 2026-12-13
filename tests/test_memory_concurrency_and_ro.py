"""L1 verification tests for PR-1: single-DB v1 idempotent migration & true read-only concurrency."""

from __future__ import annotations

import contextlib
import io
import multiprocessing
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from wiki_context.cli import main as cli_main
from wiki_context.context import PrefixACLPolicy, Principal
from wiki_context.mcp_server import KBService
from wiki_context.memory import MemoryEngine, MemoryStore
from wiki_context.memory_mcp import GlobalMemoryService
from wiki_context.scaffold import init_vault


def _mp_worker_task(args: tuple[str, int, int]) -> str:
    root_s, worker_id, ops = args
    eng = MemoryEngine(root_s, flat_layout=False)
    for i in range(ops):
        if worker_id % 2 == 0:
            eng.save(
                f"concurrent worker {worker_id} note {i} token_{worker_id}_{i}",
                kind="fact",
                scope="global",
                author=f"w{worker_id}",
                auto_merge=False,
            )
        else:
            eng.recall("concurrent worker", scope="all", limit=10, record_access=False)
    return "ok"


class MemoryConcurrencyAndReadOnlyTests(unittest.TestCase):
    def test_eight_process_concurrent_read_write_zero_busy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "memory"
            seed_eng = MemoryEngine(root, flat_layout=False)
            seed_eng.save("concurrent worker seed memory", kind="fact", scope="global", author="seed")

            ctx = multiprocessing.get_context("spawn")
            tasks = [(str(root), wid, 15) for wid in range(8)]
            with ctx.Pool(processes=8) as pool:
                results = pool.map(_mp_worker_task, tasks)

            self.assertEqual(results, ["ok"] * 8)
            notes = seed_eng.list_notes(status="active")
            # 1 seed + 4 writers * 15 notes = 61
            self.assertEqual(len(notes), 61)

    def test_access_count_preserved_across_rebuild_and_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "memory"
            eng = MemoryEngine(root, flat_layout=False)
            note, _ = eng.save("always run unittest before push", kind="rule", scope="global")
            hits = eng.recall("unittest", record_access=True)
            self.assertEqual(hits[0][0].access_count, 1)
            hits2 = eng.recall("unittest", record_access=True)
            self.assertEqual(hits2[0][0].access_count, 2)

            # Edit markdown file directly on disk (changes mtime) and resync
            raw = note.file_path.read_text(encoding="utf-8")
            note.file_path.write_text(raw + "\n", encoding="utf-8")
            os.utime(note.file_path, None)
            eng._cached_sig = ""
            reloaded = eng.get_note(note.note_id)
            self.assertIsNotNone(reloaded)
            self.assertEqual(reloaded.access_count, 2)

            # Force rebuild must preserve access_count without unlinking healthy SQLite
            count = eng.rebuild_index()
            self.assertEqual(count, 1)
            rebuilt = eng.get_note(note.note_id)
            self.assertIsNotNone(rebuilt)
            self.assertEqual(rebuilt.access_count, 2)

    def test_extra_fm_passthrough_across_save_and_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "memory"
            gdir = root / "global"
            gdir.mkdir(parents=True, exist_ok=True)
            md_path = gdir / "mem-20261203-010203-abc123.md"
            md_path.write_text(
                "---\n"
                'id: "mem-20261203-010203-abc123"\n'
                'kind: "fact"\n'
                'scope: "global"\n'
                'status: "active"\n'
                'created_at: "2026-12-03T01:02:03Z"\n'
                'custom_owner: "wxk"\n'
                "custom_list:\n"
                '  - "alpha"\n'
                '  - "beta"\n'
                "---\n\n"
                "Custom frontmatter fields must survive saves.\n",
                encoding="utf-8",
            )
            eng = MemoryEngine(root, flat_layout=False)
            eng.rebuild_index()
            n = eng.get_note("mem-20261203-010203-abc123")
            self.assertIsNotNone(n)
            self.assertEqual(n.extra_fm.get("custom_owner"), "wxk")
            self.assertEqual(n.extra_fm.get("custom_list"), ["alpha", "beta"])

            updated, _ = eng.save(
                "Updated text while preserving extra_fm.",
                note_id="mem-20261203-010203-abc123",
            )
            self.assertEqual(updated.extra_fm.get("custom_owner"), "wxk")
            self.assertEqual(updated.extra_fm.get("custom_list"), ["alpha", "beta"])
            raw_after = md_path.read_text(encoding="utf-8")
            self.assertIn('custom_owner: "wxk"', raw_after)
            self.assertIn("custom_list:", raw_after)

    def test_old_v1_schema_coexistence_and_idempotent_alter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "memory"
            gdir = root / "global"
            idx_dir = root / ".index"
            gdir.mkdir(parents=True, exist_ok=True)
            idx_dir.mkdir(parents=True, exist_ok=True)
            md_path = gdir / "mem-20261201-010203-old111.md"
            md_path.write_text(
                "---\n"
                'id: "mem-20261201-010203-old111"\n'
                'kind: "rule"\n'
                'scope: "global"\n'
                'status: "active"\n'
                'pinned: true\n'
                'importance: 0.9\n'
                'author: "agent"\n'
                'created_at: "2026-12-01T01:02:03Z"\n'
                'updated_at: "2026-12-01T01:02:03Z"\n'
                "triggers: []\n"
                "entities: []\n"
                "tags: []\n"
                "related_sources: []\n"
                "---\n\n"
                "Old schema_version=1 rule body.\n",
                encoding="utf-8",
            )
            eng_sig, _ = MemoryEngine(root, flat_layout=False)._compute_disk_signature()

            db_path = idx_dir / "memory.sqlite"
            with contextlib.closing(sqlite3.connect(str(db_path))) as con:
                con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                con.execute(
                    "CREATE TABLE memories ("
                    "id TEXT PRIMARY KEY, file_path TEXT NOT NULL, file_mtime_ns INTEGER NOT NULL, "
                    "kind TEXT NOT NULL, scope TEXT NOT NULL, project TEXT NOT NULL DEFAULT '', "
                    "agent TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, pinned INTEGER NOT NULL DEFAULT 0, "
                    "importance REAL NOT NULL DEFAULT 0.7, author TEXT NOT NULL DEFAULT '', "
                    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, valid_from TEXT NOT NULL DEFAULT '', "
                    "valid_until TEXT NOT NULL DEFAULT '', expires_at TEXT NOT NULL DEFAULT '', "
                    "supersedes TEXT NOT NULL DEFAULT '', superseded_by TEXT NOT NULL DEFAULT '', "
                    "consolidated_into TEXT NOT NULL DEFAULT '', why TEXT NOT NULL DEFAULT '', "
                    "triggers_json TEXT NOT NULL DEFAULT '[]', entities_json TEXT NOT NULL DEFAULT '[]', "
                    "tags_json TEXT NOT NULL DEFAULT '[]', related_sources_json TEXT NOT NULL DEFAULT '[]', "
                    "text TEXT NOT NULL, tokens_json TEXT NOT NULL DEFAULT '[]', "
                    "access_count INTEGER NOT NULL DEFAULT 0, last_accessed_at TEXT NOT NULL DEFAULT '')"
                )
                con.execute(
                    "CREATE VIRTUAL TABLE fts_memories USING fts5(id UNINDEXED, triggers, entities, tags, body, tokenize='ascii')"
                )
                st = md_path.stat()
                con.execute(
                    "INSERT INTO memories(id, file_path, file_mtime_ns, kind, scope, status, pinned, importance, "
                    "author, created_at, updated_at, text, access_count) "
                    "VALUES (?, ?, ?, 'rule', 'global', 'active', 1, 0.9, 'agent', '2026-12-01T01:02:03Z', "
                    "'2026-12-01T01:02:03Z', 'Old schema_version=1 rule body.', 7)",
                    ("mem-20261201-010203-old111", "global/mem-20261201-010203-old111.md", int(st.st_mtime_ns)),
                )
                con.execute(
                    "INSERT INTO fts_memories(id, triggers, entities, tags, body) VALUES (?, '', '', '', ?)",
                    ("mem-20261201-010203-old111", "old schema version rule body"),
                )
                con.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '1')")
                con.execute("INSERT INTO meta(key, value) VALUES ('last_sync_sig', ?)", (eng_sig,))
                con.commit()

            # Read path must succeed on old v1 schema via _connect_ro without upgrading or bumping
            eng = MemoryEngine(root, flat_layout=False)
            hits = eng.recall("Old schema_version", scope="all", record_access=False)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0][0].access_count, 7)

            # Write path upgrades columns via ALTER TABLE cleanly & retains access_count=7
            eng.save("New v1 companion fact", kind="fact", scope="global")
            with contextlib.closing(sqlite3.connect(str(db_path))) as con2:
                cols = {str(r[1]) for r in con2.execute("PRAGMA table_info('memories')").fetchall()}
                ver = con2.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                acc = con2.execute(
                    "SELECT access_count FROM memories WHERE id='mem-20261201-010203-old111'"
                ).fetchone()
            self.assertIn("trust_tier", cols)
            self.assertIn("extra_fm_json", cols)
            self.assertEqual(ver[0], "1")
            self.assertEqual(acc[0], 7)

    def test_corrupt_sqlite_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "memory"
            eng = MemoryEngine(root, flat_layout=False)
            note, _ = eng.save("recoverable markdown record", kind="fact", scope="global")
            eng._db_path.write_bytes(b"NOT_A_VALID_SQLITE_DATABASE_HEADER_BYTES" * 16)
            eng._cached_sig = ""

            hits = eng.recall("recoverable markdown")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0][0].note_id, note.note_id)

    def test_all_six_read_paths_stay_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            vault = Path(tmp) / "vault"
            init_vault(vault, name="ro-vault")
            (vault / "sources" / "docs").mkdir(parents=True, exist_ok=True)
            (vault / "sources" / "docs" / "guide.md").write_text("# Guide\nUse zero deps.\n", encoding="utf-8")

            # Global memory + Vault memory
            svc_mem = GlobalMemoryService(config_dir=cfg_dir)
            g_note, _ = svc_mem.engine.save("ro check global memory item", kind="fact", scope="global")
            v_store = MemoryStore(vault)
            v_note = v_store.remember(
                "ro check vault memory item",
                kind="errata",
                related_sources=["sources/docs/guide.md"],
            )

            # Force DB sync and verify read-only chmod still works for Engine.recall / Store.recall
            svc_mem.engine.list_notes()
            v_store.list_notes()
            g_db = svc_mem.engine._db_path
            v_db = v_store.engine._db_path

            # Clear in-memory caches so _connect_ro() is genuinely exercised
            svc_mem.engine._cached_sig = ""
            v_store.engine._cached_sig = ""

            os.chmod(g_db, 0o444)
            os.chmod(v_db, 0o444)
            try:
                # 1. MemoryEngine.recall
                h1 = svc_mem.engine.recall("ro check global")
                self.assertEqual(len(h1), 1)
                self.assertEqual(h1[0][0].access_count, 0)

                # 2. MemoryStore.recall
                h2 = v_store.recall("ro check vault")
                self.assertEqual(len(h2), 1)
                self.assertEqual(h2[0][0].access_count, 0)

                # 3. MemoryStore.match_for_context
                errata, standalone = v_store.match_for_context(
                    weighted_tokens={"ro": 1.5, "check": 1.5, "vault": 1.5},
                    retrieved_sources=set(),
                    policy=PrefixACLPolicy({"default": ["*"]}),
                    principal=Principal(uid="tester", groups=["all"]),
                    query="ro check vault",
                )
                self.assertEqual(errata, {})
                self.assertEqual(len(standalone), 1)
                self.assertEqual(v_store.get_note(v_note.note_id).access_count, 0)

                # 4. GlobalMemoryService.tool_recall
                r4 = svc_mem.tool_recall({"query": "ro check global"})
                self.assertEqual(r4["count"], 1)
                self.assertEqual(svc_mem.engine.get_note(g_note.note_id).access_count, 0)

                # 5. cli recall
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli_main(["memory", "recall", "ro check global", "--config-dir", str(cfg_dir)])
                self.assertEqual(rc, 0)
                self.assertEqual(svc_mem.engine.get_note(g_note.note_id).access_count, 0)

                # 6. KBService.tool_memory_recall
                kb = KBService(vault)
                try:
                    kb.context_engine.memory_store.engine._cached_sig = ""
                    r6 = kb.tool_memory_recall({"query": "ro check vault"})
                    self.assertEqual(r6["count"], 1)
                    self.assertEqual(kb.context_engine.memory_store.get_note(v_note.note_id).access_count, 0)
                finally:
                    kb.close()
            finally:
                os.chmod(g_db, 0o644)
                os.chmod(v_db, 0o644)


if __name__ == "__main__":
    unittest.main()
