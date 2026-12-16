from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wiki_context.context import Principal
from wiki_context.mcp_server import KBService
from wiki_context.memory import (
    TRUST_TIER_CONFIRMED,
    TRUST_TIER_OBSERVED,
    TRUST_TIER_UNTRUSTED,
    MemoryCASConflictError,
    MemoryEngine,
    note_file_sha256,
)
from wiki_context.memory_broker import MemoryBroker
from wiki_context.memory_dream import dream_memory, enrich_memory_note
from wiki_context.memory_mcp import GlobalMemoryService


def _write_console(cfg: Path, data: dict) -> None:
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "console.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _make_local_vault(vroot: Path, *, sensitive: bool = False, acl: dict | None = None) -> None:
    (vroot / "sources").mkdir(parents=True, exist_ok=True)
    (vroot / "mirrors").mkdir(parents=True, exist_ok=True)
    (vroot / "wiki").mkdir(parents=True, exist_ok=True)
    (vroot / "notes").mkdir(parents=True, exist_ok=True)
    (vroot / "sources" / "doc.md").write_text("# Doc\nBody fact\n", encoding="utf-8")
    (vroot / "mirrors" / "doc.md").write_text("# Doc\nBody fact\n", encoding="utf-8")
    (vroot / "wiki" / "overview.md").write_text("# Overview\nSummary\n", encoding="utf-8")
    vcfg: dict = {"name": vroot.name, "layout": "en"}
    if sensitive:
        vcfg["sensitive"] = True
    if acl is not None:
        vcfg["acl"] = acl
    (vroot / "vault.json").write_text(json.dumps(vcfg, ensure_ascii=False, indent=2), encoding="utf-8")


class TestPhase2MemoryHardening(unittest.TestCase):
    def test_global_memory_service_isolation_and_filtered_by_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "cfg"
            priv_repo = root / "secret-repo"
            pub_repo = root / "open-repo"
            priv_repo.mkdir()
            pub_repo.mkdir()

            sens_vault = root / "sens_vault"
            acl_vault = root / "acl_vault"
            pub_vault = root / "pub_vault"
            _make_local_vault(sens_vault, sensitive=True)
            _make_local_vault(acl_vault, acl={"dev": {"allow": ["sources/doc.md"], "deny": ["sources/secret"]}})
            _make_local_vault(pub_vault)

            sens_eng = MemoryEngine(sens_vault / "notes", flat_layout=True)
            sens_note, _ = sens_eng.save("Sensitive vault salary formula note", kind="insight")
            acl_eng = MemoryEngine(acl_vault / "notes", flat_layout=True)
            acl_note, _ = acl_eng.save("ACL vault restricted note", kind="insight")
            pub_eng = MemoryEngine(pub_vault / "notes", flat_layout=True)
            pub_note, _ = pub_eng.save("Public vault architecture deployment fact", kind="insight", tags=["arch"])

            _write_console(
                cfg,
                {
                    "private_projects": ["secret-repo"],
                    "vaults": [
                        {"id": "sens", "name": "SensVault", "kind": "local", "path": str(sens_vault)},
                        {"id": "acl", "name": "AclVault", "kind": "local", "path": str(acl_vault)},
                        {"id": "pub", "name": "PubVault", "kind": "local", "path": str(pub_vault)},
                    ],
                },
            )

            eng = MemoryEngine(cfg / "memory", flat_layout=False)
            n_priv, _ = eng.save("Private repo internal API token rotation rule", kind="rule", scope="project", project="secret-repo", pinned=True)
            n_pub, _ = eng.save("Open repo uses zero-dependency stdlib Python", kind="rule", scope="project", project="open-repo", pinned=True)
            n_dsh, _ = eng.save("DSH client session layout hint", kind="fact", scope="agent", agent="dsh")
            n_claude, _ = eng.save("Claude client formatting hint", kind="fact", scope="agent", agent="claude")

            old_client = os.environ.get("WCTX_CLIENT")
            old_internal = os.environ.get("WCTX_INTERNAL_MODEL")
            os.environ["WCTX_CLIENT"] = "claude"
            os.environ["WCTX_INTERNAL_MODEL"] = "1"
            try:
                svc = GlobalMemoryService(cfg)
                ctx = svc.tool_context({})
                self.assertEqual([v["id"] for v in ctx["registered_vaults"]], ["pub"])
                self.assertEqual(ctx["total_active"], 2)  # n_pub + n_claude only
                self.assertEqual(ctx["core_count"], 1)  # n_pub only

                # wiki-memory://core must not expose private_projects
                core_res = svc.read_resource("wiki-memory://core")["text"]
                self.assertIn("open-repo", core_res)
                self.assertNotIn("secret-repo", core_res)

                # Even passing existing local path for private_projects cannot bypass exclusion
                rec_priv = svc.tool_recall({"query": "token", "scope": "all", "project": str(priv_repo)})
                self.assertEqual(rec_priv["memories"], [])

                # Sensitive & ACL-governed vaults excluded unconditionally
                by_id_mixed = svc.tool_recall({"ids": [n_priv.note_id, n_pub.note_id, n_dsh.note_id, sens_note.note_id, acl_note.note_id, pub_note.note_id]})
                self.assertEqual([m["id"] for m in by_id_mixed["memories"]], [n_pub.note_id])
                self.assertEqual([m["id"] for m in by_id_mixed.get("vault_memories", [])], [pub_note.note_id])

                # Vault-scoped by_id even when query == "" and count obeys limit
                by_v = svc.tool_recall({"id": pub_note.note_id, "vault": "pub"})
                self.assertEqual(by_v["memories"], [])
                self.assertEqual([m["id"] for m in by_v["vault_memories"]], [pub_note.note_id])
                limited = svc.tool_recall({"ids": [n_pub.note_id, n_claude.note_id], "limit": 1})
                self.assertEqual(limited["count"], 1)
                self.assertEqual(len(limited["memories"]), 1)

                # Target visibility enforced on tool_save(id=/supersedes=) and tool_forget(id=)
                self.assertIn("error", svc.tool_save({"text": "overwrite", "id": n_priv.note_id}))
                self.assertIn("error", svc.tool_save({"text": "supersede", "supersedes": n_dsh.note_id}))
                self.assertIn("error", svc.tool_forget({"id": n_priv.note_id}))

                # MemoryEngine.get_note remains raw for internal callers
                self.assertIsNotNone(eng.get_note(n_priv.note_id))

                # Unknown / cli client cannot read or write scope="agent"
                os.environ["WCTX_CLIENT"] = "cli"
                svc_cli = GlobalMemoryService(cfg)
                self.assertEqual(svc_cli.tool_recall({"id": n_claude.note_id})["memories"], [])
                self.assertIn("error", svc_cli.tool_save({"text": "cli agent note", "scope": "agent"}))
                broker_cli = MemoryBroker(cfg, client_name="cli", engine=eng)
                self.assertEqual(broker_cli.by_id([n_claude.note_id, n_pub.note_id])[0]["id"], n_pub.note_id)
                self.assertEqual(len(broker_cli.by_id([n_claude.note_id])), 0)
            finally:
                if old_client is None:
                    os.environ.pop("WCTX_CLIENT", None)
                else:
                    os.environ["WCTX_CLIENT"] = old_client
                if old_internal is None:
                    os.environ.pop("WCTX_INTERNAL_MODEL", None)
                else:
                    os.environ["WCTX_INTERNAL_MODEL"] = old_internal

    def test_tool_save_pinned_guard_and_dedup_conflicts_and_status_active_only_on_supersede(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "cfg"
            _write_console(cfg, {})
            old_client = os.environ.get("WCTX_CLIENT")
            os.environ["WCTX_CLIENT"] = "claude"
            try:
                svc = GlobalMemoryService(cfg)
                p1 = svc.tool_save({
                    "text": "Deployment billing service runs on port 8080 in prod",
                    "kind": "fact",
                    "scope": "global",
                    "pinned": True,
                })
                # MCP implicit auto_supersede=True must not overwrite pinned=True note
                p2 = svc.tool_save({
                    "text": "Deployment billing service switched and now runs on port 9090 in prod",
                    "kind": "fact",
                    "scope": "global",
                })
                self.assertNotIn("auto_superseded_id", p2)
                self.assertEqual(p2["blocked_reasons"][p1["id"]], "pinned_guard")
                self.assertEqual(svc.engine.get_note(p1["id"]).status, "active")

                # Explicit supersedes succeeds, and superseding a non-active note raises ValueError
                p3 = svc.tool_save({
                    "text": "Deployment port for billing service updated to 9090",
                    "kind": "fact",
                    "scope": "global",
                    "supersedes": p1["id"],
                })
                self.assertEqual(p3["action"], "superseded")
                with self.assertRaises(ValueError):
                    svc.engine.save("Reuse old supersede", supersedes=p1["id"])

                # Updating an archived note in-place via note_id= remains allowed
                svc.engine.update_status(p2["id"], "archived", reason="test")
                edited = svc.engine.save("Updated archived fact", note_id=p2["id"])
                self.assertEqual(edited[0].status, "archived")
                self.assertEqual(edited[0].text, "Updated archived fact")

                # Shorter/equal jaccard >= 0.82 rewording merges AND preserves other-note conflicts
                base_note, _ = svc.engine.save(
                    "Gateway timeout threshold equals 45 seconds in cluster alpha service",
                    kind="fact",
                    scope="global",
                    auto_merge=False,
                )
                other_conflict, _ = svc.engine.save(
                    "Gateway timeout threshold equals 10 seconds in cluster alpha service",
                    kind="fact",
                    scope="global",
                    auto_merge=False,
                )
                # Ensure other_conflict stays active, now save slight rewording matching base_note
                merged_res, m_meta = svc.engine.save(
                    "Gateway timeout threshold equals 45 seconds in cluster alpha service!",
                    kind="fact",
                    scope="global",
                    auto_merge=True,
                )
                self.assertEqual(m_meta["action"], "merged")
                self.assertEqual(merged_res.note_id, base_note.note_id)
                self.assertTrue(any(s["id"] == other_conflict.note_id for s in m_meta["similar_existing"]))
            finally:
                if old_client is None:
                    os.environ.pop("WCTX_CLIENT", None)
                else:
                    os.environ["WCTX_CLIENT"] = old_client

    def test_dream_reparse_cas_mixed_tier_01_isolation_and_multi_file_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            eng = MemoryEngine(Path(tmp) / "memory", flat_layout=False)
            n_u0, _ = eng.save("Draft API uses retry count 3 on staging cluster", kind="fact", scope="global", trust_tier=TRUST_TIER_UNTRUSTED)
            n_o1, _ = eng.save("Observed API uses retry count 3 on staging cluster now", kind="fact", scope="global", trust_tier=TRUST_TIER_OBSERVED)
            n_c2a, _ = eng.save("Release branch uses strict semver tags always", kind="rule", scope="global", trust_tier=TRUST_TIER_CONFIRMED)
            n_c2b, _ = eng.save("Release branch requires changelog entry per semver tag", kind="rule", scope="global", trust_tier=TRUST_TIER_CONFIRMED)
            n_enr, _ = eng.save("Local SQLite runs WAL mode with busy timeout", kind="fact", scope="global", trust_tier=TRUST_TIER_CONFIRMED)

            call_idx = 0

            def mock_llm(sys_p: str, usr_p: str) -> str:
                nonlocal call_idx
                call_idx += 1
                # Simulate external edit on n_c2a right during LLM call!
                n_c2a.file_path.write_text(
                    n_c2a.file_path.read_text(encoding="utf-8").replace("always", "always edited externally"),
                    encoding="utf-8",
                )
                return json.dumps({
                    "merge": [
                        # Mixed [0, 1] must be skipped cleanly without partial write!
                        {"source_ids": [n_u0.note_id, n_o1.note_id], "merged_text": "Should not merge 0 and 1", "kind": "fact"},
                        # [2, 2] hits CAS mismatch due to external edit, must isolate error & not abort enrich/rebuild!
                        {"source_ids": [n_c2a.note_id, n_c2b.note_id], "merged_text": "Merged confirmed rules", "kind": "rule"},
                    ],
                    "enrich": [
                        {"id": n_enr.note_id, "add_triggers": ["WAL", "SQLite 锁"]},
                        {"id": n_c2a.note_id, "add_triggers": ["semver"]},
                    ],
                })

            rep = dream_memory(eng, llm_fn=mock_llm, dry_run=False)
            # Mixed [0,1] skipped cleanly (both stay active)
            self.assertEqual(eng.get_note(n_u0.note_id).status, "active")
            self.assertEqual(eng.get_note(n_o1.note_id).status, "active")
            # CAS protected externally modified n_c2a & recorded error while still enriching n_enr!
            self.assertIn("edited externally", n_c2a.file_path.read_text(encoding="utf-8"))
            self.assertTrue(any("changed on disk before merge" in e for e in rep["errors"]))
            self.assertTrue(any(e["id"] == n_enr.note_id for e in rep["enriched"]))

            # enrich_memory_note CAS conflict test
            def mock_stale_enrich(sys_p: str, usr_p: str) -> str:
                n_enr.file_path.write_text(
                    n_enr.file_path.read_text(encoding="utf-8") + "\n# external append\n",
                    encoding="utf-8",
                )
                return json.dumps({"kind": "fact", "triggers": ["concurrent"], "entities": [], "tags": [], "why": "test", "pinned": False})

            with self.assertRaises(MemoryCASConflictError):
                enrich_memory_note(eng, n_enr.note_id, llm_fn=mock_stale_enrich)

            # Multi-file rollback on save(supersedes=...) SQLite failure restores old .md & removes new .md
            old_bytes = n_c2b.file_path.read_bytes()
            before_files = set(eng.root_dir.rglob("*.md"))
            with mock.patch.object(eng, "_commit", side_effect=RuntimeError("simulated sqlite failure")):
                with self.assertRaises(RuntimeError):
                    eng.save("Replacement rule text", kind="rule", scope="global", supersedes=n_c2b.note_id)
            after_files = set(eng.root_dir.rglob("*.md"))
            self.assertEqual(before_files, after_files)
            self.assertEqual(n_c2b.file_path.read_bytes(), old_bytes)

            # delete_note restores .md on SQLite failure
            with mock.patch.object(eng, "_delete_sql_row", side_effect=RuntimeError("simulated delete failure")):
                with self.assertRaises(RuntimeError):
                    eng.delete_note(n_c2b.note_id)
            self.assertTrue(n_c2b.file_path.is_file())
            self.assertEqual(n_c2b.file_path.read_bytes(), old_bytes)

            # update_note cross-dir move keeps old file intact if SQLite commit fails
            p_note, _ = eng.save("Project scoped fact to move", kind="fact", scope="project", project="proj-a")
            old_path = p_note.file_path
            with mock.patch.object(eng, "_commit", side_effect=RuntimeError("simulated move failure")):
                with self.assertRaises(RuntimeError):
                    eng.update_note(p_note.note_id, scope="global")
            self.assertTrue(old_path.is_file())
            self.assertFalse((eng.root_dir / "global" / old_path.name).exists())

    def test_intra_store_path_stem_collision_and_kb_service_by_id_acl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "cfg"
            _write_console(cfg, {})
            vroot = root / "vault"
            _make_local_vault(
                vroot,
                acl={"dev": {"allow": ["sources/doc.md"], "deny": ["sources/secret"]}},
            )
            (vroot / "sources" / "secret").mkdir(parents=True, exist_ok=True)
            (vroot / "sources" / "secret" / "doc.md").write_text("# Secret Doc\nTop secret\n", encoding="utf-8")

            g_eng = MemoryEngine(cfg / "memory", flat_layout=False)
            (g_eng.root_dir / "global").mkdir(parents=True, exist_ok=True)
            (g_eng.root_dir / "projects" / "p1").mkdir(parents=True, exist_ok=True)
            # Two hand-authored .md files omitting id: with same filename stem, including incremental sync!
            p_proj = g_eng.root_dir / "projects" / "p1" / "shared-name.md"
            p_glob = g_eng.root_dir / "global" / "shared-name.md"
            p_proj.write_text("# Project hand note\nFirst indexed content\n", encoding="utf-8")
            self.assertEqual(len(g_eng.list_notes(status="active")), 1)
            p_glob.write_text("# Global hand note\nSecond indexed content\n", encoding="utf-8")
            self.assertEqual(len(g_eng.list_notes(status="active")), 2)
            # Modify BOTH colliding files before incremental sync -> neither row may be deleted!
            p_proj.write_text("# Project hand note\nEdited project content\n", encoding="utf-8")
            p_glob.write_text("# Global hand note\nEdited global content\n", encoding="utf-8")
            os.utime(p_proj, ns=(p_proj.stat().st_atime_ns, p_proj.stat().st_mtime_ns + 1_000_000))
            os.utime(p_glob, ns=(p_glob.stat().st_atime_ns, p_glob.stat().st_mtime_ns + 1_000_000))
            inc_notes = g_eng.list_notes(status="active")
            self.assertEqual(len(inc_notes), 2)
            lint = g_eng.lint_memory(apply_expire=False)
            notes = g_eng.list_notes(status="active")
            self.assertEqual(len(notes), 2)
            self.assertEqual(len(lint["id_collisions"]), 1)

            # KBService by_id filters by ACL and catches PermissionError
            svc = KBService(vroot, local_memory=False)
            sec_note, _ = svc.context_engine.memory_store.remember_with_meta(
                "Secret doc errata note",
                kind="errata",
                related_sources=["sources/secret/doc.md"],
            )
            pub_note, _ = svc.context_engine.memory_store.remember_with_meta(
                "Public doc note",
                kind="insight",
                related_sources=["sources/doc.md"],
            )
            non_hr = Principal(uid="alice", groups=("dev",))
            res = svc.tool_memory_recall({"ids": [sec_note.note_id, pub_note.note_id]}, principal=non_hr)
            self.assertEqual([m["id"] for m in res["memories"]], [pub_note.note_id])

            res_fgt = svc.tool_forget({"note_id": pub_note.note_id}, principal=non_hr)
            self.assertTrue(res_fgt["archived"])


if __name__ == "__main__":
    unittest.main()
