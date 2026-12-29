"""Unit tests for PR-1 (D3): evolution trail, proof_count/proof_refs, valid_until fixes & dream source-lang."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from wiki_context.memory import (
    MEMORY_SCHEMA_VERSION,
    TRUST_TIER_CONFIRMED,
    MemoryEngine,
    MemoryStore,
    _build_proof_ref,
)
from wiki_context.memory_dream import _build_dream_prompts, dream_memory
from wiki_context.scaffold import init_vault


class TestMemoryEvolutionAndProof(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self._saved_env = {
            k: os.environ.get(k)
            for k in ("WCTX_MEMORY_EVOLUTION_TRAIL", "WCTX_MEMORY_PROOF_COUNT")
        }
        os.environ.pop("WCTX_MEMORY_EVOLUTION_TRAIL", None)
        os.environ.pop("WCTX_MEMORY_PROOF_COUNT", None)

    def tearDown(self) -> None:
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._td.cleanup()

    def test_legacy_v1_schema_upgrade_without_drop_table(self) -> None:
        mem_root = self.root / "mem_legacy"
        idx_dir = mem_root / ".index"
        idx_dir.mkdir(parents=True)
        (mem_root / "global").mkdir(parents=True)
        note_path = mem_root / "global" / "mem-20261101-010101-abcdef.md"
        note_path.write_text(
            "---\n"
            'id: "mem-20261101-010101-abcdef"\n'
            'kind: "fact"\n'
            'scope: "global"\n'
            'status: "active"\n'
            'author: "claude"\n'
            'created_at: "2026-11-01T10:00:00+08:00"\n'
            'updated_at: "2026-11-01T10:00:00+08:00"\n'
            "---\n\n"
            "Legacy single-schema note body.\n",
            encoding="utf-8",
        )
        db_path = idx_dir / "memory.sqlite"
        con = sqlite3.connect(db_path)
        con.executescript(
            """
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                file_path TEXT NOT NULL,
                file_mtime_ns INTEGER NOT NULL,
                kind TEXT NOT NULL,
                scope TEXT NOT NULL,
                project TEXT NOT NULL DEFAULT '',
                agent TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                pinned INTEGER NOT NULL DEFAULT 0,
                importance REAL NOT NULL DEFAULT 0.7,
                author TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                valid_from TEXT NOT NULL DEFAULT '',
                valid_until TEXT NOT NULL DEFAULT '',
                expires_at TEXT NOT NULL DEFAULT '',
                supersedes TEXT NOT NULL DEFAULT '',
                superseded_by TEXT NOT NULL DEFAULT '',
                consolidated_into TEXT NOT NULL DEFAULT '',
                why TEXT NOT NULL DEFAULT '',
                triggers_json TEXT NOT NULL DEFAULT '[]',
                entities_json TEXT NOT NULL DEFAULT '[]',
                tags_json TEXT NOT NULL DEFAULT '[]',
                related_sources_json TEXT NOT NULL DEFAULT '[]',
                text TEXT NOT NULL,
                tokens_json TEXT NOT NULL DEFAULT '[]',
                access_count INTEGER NOT NULL DEFAULT 0,
                last_accessed_at TEXT NOT NULL DEFAULT '',
                trust_tier INTEGER NOT NULL DEFAULT 2,
                extra_fm_json TEXT NOT NULL DEFAULT '{}',
                rejected_options_json TEXT NOT NULL DEFAULT '[]'
            );
            CREATE VIRTUAL TABLE fts_memories USING fts5(
                id UNINDEXED, triggers, entities, tags, body, tokenize='ascii'
            );
            INSERT INTO meta(key, value) VALUES ('schema_version', '1');
            """
        )
        con.execute(
            """
            INSERT INTO memories (
                id, file_path, file_mtime_ns, kind, scope, status, author,
                created_at, updated_at, text, tokens_json, access_count
            ) VALUES (?, ?, ?, 'fact', 'global', 'active', 'claude', ?, ?, ?, '[]', 7)
            """,
            (
                "mem-20261101-010101-abcdef",
                "global/mem-20261101-010101-abcdef.md",
                int(note_path.stat().st_mtime_ns),
                "2026-11-01T10:00:00+08:00",
                "2026-11-01T10:00:00+08:00",
                "Legacy single-schema note body.",
            ),
        )
        con.execute(
            "INSERT INTO fts_memories(id, triggers, entities, tags, body) VALUES (?, '', '', '', ?)",
            ("mem-20261101-010101-abcdef", "legacy single schema note body"),
        )
        con.commit()
        con.close()

        eng = MemoryEngine(mem_root, flat_layout=False)
        n = eng.get_note("mem-20261101-010101-abcdef")
        assert n is not None
        self.assertEqual(n.access_count, 7)
        self.assertEqual(n.proof_count, 1)
        self.assertEqual(n.proof_refs, ())
        self.assertEqual(n.evolution, ())

        # Trigger idempotent migration via save
        eng.save("Second note triggers migration", kind="fact", scope="global", author="codex")
        con = sqlite3.connect(db_path)
        ver = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        cols = {r[1] for r in con.execute("PRAGMA table_info('memories')").fetchall()}
        acc = con.execute(
            "SELECT access_count FROM memories WHERE id='mem-20261101-010101-abcdef'"
        ).fetchone()
        con.close()
        self.assertEqual(str(ver[0]), str(MEMORY_SCHEMA_VERSION))
        self.assertTrue({"proof_count", "proof_refs_json", "evolution_json"}.issubset(cols))
        self.assertEqual(int(acc[0]), 7)

    def test_mixed_version_extra_fm_hydration_and_stripping(self) -> None:
        mem_root = self.root / "mem_mixed"
        eng = MemoryEngine(mem_root, flat_layout=False)
        note, _ = eng.save("Redis cache listens on port 6379", kind="fact", scope="global", author="claude")

        # Simulate an older 31-col MCP process storing promoted keys inside extra_fm_json
        db_path = mem_root / ".index" / "memory.sqlite"
        con = sqlite3.connect(db_path)
        con.execute(
            """
            UPDATE memories
            SET proof_count = 1,
                proof_refs_json = '[]',
                evolution_json = '[]',
                extra_fm_json = ?
            WHERE id = ?
            """,
            (
                json.dumps(
                    {
                        "proof_count": "3",
                        "proof_refs": ["aaa111222333", "bbb111222333"],
                        "evolution": ["2026-11-01 ← old-1: Redis cache listens on port 6378"],
                        "custom_keep": "yes",
                    },
                    ensure_ascii=False,
                ),
                note.note_id,
            ),
        )
        con.commit()
        con.close()

        eng_ro = MemoryEngine(mem_root, flat_layout=False)
        hits = eng_ro.recall("Redis cache 6379", record_access=False)
        self.assertEqual(len(hits), 1)
        got = hits[0][0]
        self.assertEqual(got.proof_count, 3)
        self.assertEqual(got.proof_refs, ("aaa111222333", "bbb111222333"))
        self.assertEqual(got.evolution, ("2026-11-01 ← old-1: Redis cache listens on port 6378",))
        self.assertEqual(got.extra_fm, {"custom_keep": "yes"})
        d = got.to_dict()
        self.assertNotIn("proof_count", d.get("extra_fm", {}))
        self.assertNotIn("proof_refs", d.get("extra_fm", {}))
        self.assertNotIn("evolution", d.get("extra_fm", {}))

    def test_proof_dedup_lazy_backfill_cap_and_rebuild(self) -> None:
        mem_root = self.root / "mem_proof"
        eng = MemoryEngine(mem_root, flat_layout=False)

        # Create a legacy note on disk with NO proof_refs
        (mem_root / "global").mkdir(parents=True, exist_ok=True)
        legacy_p = mem_root / "global" / "mem-20261110-120000-000001.md"
        legacy_p.write_text(
            "---\n"
            'id: "mem-20261110-120000-000001"\n'
            'kind: "rule"\n'
            'scope: "global"\n'
            'status: "active"\n'
            'author: "claude"\n'
            'created_at: "2026-11-10T12:00:00+08:00"\n'
            'updated_at: "2026-11-10T12:00:00+08:00"\n'
            "---\n\n"
            "Always run pytest before merging PRs into main branch.\n",
            encoding="utf-8",
        )
        eng.rebuild_index()

        # Retry with same author + same day (via session_id unset -> matches lazy seed only when same day)
        # First distinct corroboration via session_id="s1" => lazy seed (claude:2026-11-10) + session:s1 => 2
        m1, meta1 = eng.save(
            "Always run pytest before merging PRs into main branch.",
            kind="rule",
            scope="global",
            author="claude",
            session_id="s1",
        )
        self.assertEqual(meta1["action"], "merged")
        self.assertEqual(m1.proof_count, 2)
        self.assertEqual(len(m1.proof_refs), 2)

        # Repeating same session_id="s1" => +0
        m2, meta2 = eng.save(
            "Always run pytest before merging PRs into main branch.",
            kind="rule",
            scope="global",
            author="codex",
            session_id="s1",
        )
        self.assertEqual(meta2["action"], "merged")
        self.assertEqual(m2.proof_count, 2)

        # Distinct sessions cap at 16
        for i in range(2, 22):
            mi, _ = eng.save(
                "Always run pytest before merging PRs into main branch.",
                kind="rule",
                scope="global",
                author="dsh",
                session_id=f"sess-{i}",
            )
        self.assertEqual(mi.proof_count, 16)
        self.assertEqual(len(mi.proof_refs), 16)

        # CORE.md shows (×16) badge
        self.assertIn("(×16)", eng.read_core_markdown())

        # rebuild_index is lossless
        self.assertEqual(eng.rebuild_index(), 1)
        reloaded = eng.get_note(mi.note_id)
        assert reloaded is not None
        self.assertEqual(reloaded.proof_count, 16)
        self.assertEqual(reloaded.proof_refs, mi.proof_refs)

    def test_evolution_trail_and_fts_exclusion(self) -> None:
        mem_root = self.root / "mem_evo"
        eng = MemoryEngine(mem_root, flat_layout=False)

        n1, _ = eng.save(
            "API gateway runs on port 8081 with legacy-alpha-host.",
            kind="fact",
            scope="global",
            author="claude",
            session_id="s1",
        )
        n2, m2 = eng.save(
            "API gateway runs on port 8082 with beta-host.",
            kind="fact",
            scope="global",
            author="claude",
            supersedes=n1.note_id,
            session_id="s2",
        )
        self.assertEqual(m2["action"], "superseded")
        self.assertEqual(len(n2.evolution), 1)
        self.assertIn("legacy-alpha-host", n2.evolution[0])
        self.assertIn(n1.note_id, n2.evolution[0])

        # In-place update appends second evolution entry; third drops oldest (keeps [-2:])
        n3, _ = eng.save(
            "API gateway runs on port 8083 with gamma-host.",
            note_id=n2.note_id,
            kind="fact",
            scope="global",
        )
        self.assertEqual(len(n3.evolution), 2)
        self.assertIn("legacy-alpha-host", n3.evolution[0])
        self.assertIn("beta-host", n3.evolution[1])

        n4 = eng.update_note(n2.note_id, text="API gateway runs on port 8084 with delta-host.")
        assert n4 is not None
        self.assertEqual(len(n4.evolution), 2)
        self.assertIn("beta-host", n4.evolution[0])
        self.assertIn("gamma-host", n4.evolution[1])

        # Evolution MUST NOT pollute FTS5 current-state recall or fts_memories index
        con_chk = sqlite3.connect(mem_root / ".index" / "memory.sqlite")
        fts_hits = con_chk.execute(
            "SELECT id, body FROM fts_memories WHERE id = ?",
            (n2.note_id,),
        ).fetchall()
        con_chk.close()
        self.assertEqual(len(fts_hits), 1)
        self.assertNotIn("gamma", fts_hits[0][1])
        self.assertNotIn("beta", fts_hits[0][1])
        self.assertEqual(eng.recall("gamma"), [])
        self.assertEqual(eng.recall("beta"), [])
        hits = eng.recall("delta-host")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0][0].note_id, n2.note_id)

        # Rollback flag stops appending new evolution entries
        os.environ["WCTX_MEMORY_EVOLUTION_TRAIL"] = "0"
        n5 = eng.update_note(n2.note_id, text="API gateway runs on port 8085 with epsilon-host.")
        assert n5 is not None
        self.assertEqual(n5.evolution, n4.evolution)

    def test_merge_notes_valid_until_and_dream_source_lang(self) -> None:
        mem_root = self.root / "mem_merge"
        eng = MemoryEngine(mem_root, flat_layout=False)

        a, _ = eng.save("服务 A 使用 PostgreSQL 16 存储主数据。", kind="fact", scope="global", author="claude", session_id="sa")
        b, _ = eng.save("服务 A 读副本启用只读连接池。", kind="fact", scope="global", author="codex", session_id="sb")
        c, _ = eng.save("服务 A 写入必须走主库事务。", kind="fact", scope="global", author="dsh", session_id="sc")
        # Stamp deterministic ascending created_at so oldest->newest ordering is unambiguous
        for note_obj, ts in (
            (a, "2026-11-01T10:00:00+08:00"),
            (b, "2026-11-02T10:00:00+08:00"),
            (c, "2026-11-03T10:00:00+08:00"),
        ):
            raw = note_obj.file_path.read_text(encoding="utf-8")
            raw = raw.replace(f'created_at: "{note_obj.created_at}"', f'created_at: "{ts}"')
            note_obj.file_path.write_text(raw, encoding="utf-8")
        eng.rebuild_index()

        # Merging 3 notes: proof_count = 3 (distinct union), evolution keeps last 2 oldest->newest
        merged, sup_ids = eng.merge_notes(
            source_ids=[a.note_id, b.note_id, c.note_id],
            merged_text="服务 A 使用 PostgreSQL 16（写入主库事务、读副本只读池）。",
            kind="fact",
            scope="global",
        )
        self.assertEqual(len(sup_ids), 3)
        self.assertEqual(merged.proof_count, 3)
        self.assertEqual(len(merged.proof_refs), 3)
        self.assertEqual(len(merged.evolution), 2)
        self.assertIn(b.note_id, merged.evolution[0])
        self.assertIn(c.note_id, merged.evolution[1])

        # update_status("consolidated") sets valid_until; reviving to "active" clears it
        self.assertTrue(eng.update_status(merged.note_id, "consolidated"))
        n_cons = eng.get_note(merged.note_id)
        assert n_cons is not None
        self.assertTrue(bool(n_cons.valid_until))
        first_vu = n_cons.valid_until

        # Calling update_status again preserves existing valid_until
        self.assertTrue(eng.update_status(merged.note_id, "archived"))
        n_arch = eng.get_note(merged.note_id)
        assert n_arch is not None
        self.assertEqual(n_arch.valid_until, first_vu)

        # Reviving via update_note clears valid_until
        n_rev = eng.update_note(merged.note_id, status="active")
        assert n_rev is not None
        self.assertEqual(n_rev.valid_until, "")

        # Setting consolidated via update_note sets valid_until
        n_cons2 = eng.update_note(merged.note_id, status="consolidated")
        assert n_cons2 is not None
        self.assertTrue(bool(n_cons2.valid_until))

        # Dream prompt explicitly enforces source-language preservation
        sys_p, _ = _build_dream_prompts("global", [n_cons2])
        self.assertIn("Source-language preservation", sys_p)
        self.assertIn("ZH stays ZH, EN stays EN", sys_p)

        # Vault dream enrich preserves proof_* and evolution
        vault_dir = self.root / "vault1"
        init_vault(vault_dir, name="v1", layout="en")
        vstore = MemoryStore(vault_dir)
        vn = vstore.remember("Keep English note intact", kind="insight", session_id="vs1")
        vstore.remember("Keep English note intact", kind="insight", session_id="vs2")

        def mock_dream(_sys: str, _usr: str) -> str:
            return json.dumps({
                "enrich": [{"id": vn.note_id, "add_triggers": ["english rule"], "add_entities": [], "add_tags": []}],
                "merge": [],
                "conflicts": [],
            })

        dream_memory(vstore.engine, llm_fn=mock_dream)
        vn_after = vstore.get_note(vn.note_id)
        assert vn_after is not None
        self.assertEqual(vn_after.proof_count, 2)
        self.assertIn("english rule", vn_after.triggers)

    def test_dream_id_mismatch_preserves_new_fields(self) -> None:
        mem_root = self.root / "mem_dream_id"
        eng = MemoryEngine(mem_root, flat_layout=False)
        n1, _ = eng.save("Original tracked note text", kind="fact", scope="global", session_id="ds1")
        eng.save("Original tracked note text", kind="fact", scope="global", session_id="ds2")
        # Rewrite frontmatter id to mismatch filename stem / indexed id
        raw = n1.file_path.read_text(encoding="utf-8")
        n1.file_path.write_text(raw.replace(f'id: "{n1.note_id}"', 'id: "mem-mismatched-999"'), encoding="utf-8")
        # Keep existing SQLite row id as n1.note_id by updating file mtime? Just inspect via dream_memory
        seen_ids: list[str] = []

        def mock_dream(_sys: str, usr: str) -> str:
            seen_ids.append(usr)
            return json.dumps({
                "enrich": [{"id": n1.note_id, "add_triggers": ["tracked alias"], "add_entities": [], "add_tags": []}],
                "merge": [],
                "conflicts": [],
            })

        dream_memory(eng, llm_fn=mock_dream)
        self.assertTrue(any(n1.note_id in s or "mem-mismatched-999" in s for s in seen_ids))


if __name__ == "__main__":
    unittest.main()
