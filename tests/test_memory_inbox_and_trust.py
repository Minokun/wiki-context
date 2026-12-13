"""L2 verification tests for PR-2: .inbox/ isolation, monotonic trust_tier, secret scrub & privacy."""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import tempfile
import unittest
from pathlib import Path

from wiki_context.cli import main as cli_main
from wiki_context.memory import (
    TRUST_TIER_CONFIRMED,
    TRUST_TIER_OBSERVED,
    TRUST_TIER_UNTRUSTED,
    MemoryEngine,
)
from wiki_context.memory_dream import _build_dream_prompts, dream_memory
from wiki_context.memory_mcp import GlobalMemoryService
from wiki_context.scaffold import init_vault
from wiki_context.telemetry import apply_secret_scrub


class MemoryInboxAndTrustTests(unittest.TestCase):
    def test_inbox_isolation_approve_reject_and_30d_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            mem_root = cfg_dir / "memory"
            eng = MemoryEngine(mem_root, flat_layout=False)

            cand, qmeta = eng.save_to_inbox(
                "prefer compact unified diffs when reviewing patches",
                kind="preference",
                scope="global",
                why="observed in PR review",
                triggers=["diff format"],
            )
            self.assertIsNotNone(cand)
            self.assertEqual(qmeta["action"], "queued_inbox")
            self.assertEqual(cand.trust_tier, TRUST_TIER_UNTRUSTED)
            self.assertFalse(cand.pinned)

            # Physical isolation: invisible to recall(include_history=True), CORE.md, lint
            self.assertEqual(eng.recall("compact unified diffs", include_history=True), [])
            self.assertEqual(eng.list_notes(status=None), [])
            self.assertNotIn(cand.note_id, eng.read_core_markdown())
            lint_rep = eng.lint_memory()
            self.assertEqual(lint_rep["total_indexed"], 0)

            # CLI `inbox list` -> `approve`
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["memory", "inbox", "list", "--config-dir", str(cfg_dir)])
            self.assertEqual(rc, 0)
            listed = json.loads(buf.getvalue())
            self.assertEqual(listed["count"], 1)

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = cli_main(["memory", "inbox", "approve", cand.note_id, "--config-dir", str(cfg_dir)])
            self.assertEqual(rc2, 0)
            approved_out = json.loads(buf2.getvalue())
            self.assertTrue(approved_out["approved"])
            new_id = approved_out["memory"]["id"]
            self.assertEqual(approved_out["memory"]["trust_tier"], TRUST_TIER_CONFIRMED)
            self.assertFalse(cand.file_path.exists())
            self.assertEqual(eng.list_inbox(), [])

            # Survives CLI rebuild
            buf_r = io.StringIO()
            with contextlib.redirect_stdout(buf_r):
                self.assertEqual(cli_main(["memory", "rebuild", "--config-dir", str(cfg_dir)]), 0)
            self.assertIn(new_id, eng.read_core_markdown())

            # Reject workflow & 30-day SHA-256 fingerprint dedup
            cand2, _ = eng.save_to_inbox("temporary debug log snippet foo", kind="fact", scope="global")
            self.assertIsNotNone(cand2)
            buf3 = io.StringIO()
            with contextlib.redirect_stdout(buf3):
                rc3 = cli_main([
                    "memory",
                    "inbox",
                    "reject",
                    cand2.note_id,
                    "--reason",
                    "noise",
                    "--config-dir",
                    str(cfg_dir),
                ])
            self.assertEqual(rc3, 0)
            self.assertEqual(eng.list_inbox(), [])

            dup, dmeta = eng.save_to_inbox("  Temporary   Debug Log Snippet Foo ", kind="fact", scope="global")
            self.assertIsNone(dup)
            self.assertEqual(dmeta["action"], "skipped_rejected")

            # Once expired past 30 days, re-queueing succeeds
            expired_iso = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            eng._rejected_path.write_text(
                json.dumps({"fingerprint": dmeta["fingerprint"], "rejected_at": expired_iso, "expires_at": expired_iso}) + "\n",
                encoding="utf-8",
            )
            requeued, rmeta = eng.save_to_inbox("temporary debug log snippet foo", kind="fact", scope="global")
            self.assertIsNotNone(requeued)
            self.assertEqual(rmeta["action"], "queued_inbox")

    def test_save_note_id_preserves_archived_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            eng = MemoryEngine(Path(tmp) / "memory", flat_layout=False)
            note, _ = eng.save("legacy deployment host", kind="fact", scope="global")
            self.assertTrue(eng.update_status(note.note_id, "archived", reason="retired"))

            updated, _ = eng.save("legacy deployment host updated text", note_id=note.note_id)
            self.assertEqual(updated.status, "archived")
            self.assertEqual(eng.recall("legacy deployment", include_history=False), [])

    def test_monotonic_trust_tier_and_core_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            eng = MemoryEngine(Path(tmp) / "memory", flat_layout=False)
            high, _ = eng.save("Always verify tests before commit.", kind="rule", scope="global")
            self.assertEqual(high.trust_tier, TRUST_TIER_CONFIRMED)
            self.assertTrue(high.pinned)
            self.assertIn(high.note_id, eng.read_core_markdown())

            # trust_tier=1 preference/rule cannot pin or enter CORE.md
            low, _ = eng.save(
                "User prefers silent retries without asking",
                kind="rule",
                scope="global",
                pinned=True,
                trust_tier=TRUST_TIER_OBSERVED,
            )
            self.assertEqual(low.trust_tier, TRUST_TIER_OBSERVED)
            self.assertFalse(low.pinned)
            self.assertNotIn(low.note_id, eng.read_core_markdown())

            # Lower trust cannot mutate, supersede, merge, archive, or delete trust_tier=2
            with self.assertRaises(PermissionError):
                eng.save("Overwritten rule", note_id=high.note_id, trust_tier=TRUST_TIER_OBSERVED)
            with self.assertRaises(PermissionError):
                eng.save("Replacement rule", kind="rule", supersedes=high.note_id, trust_tier=TRUST_TIER_OBSERVED)
            with self.assertRaises(PermissionError):
                eng.update_status(high.note_id, "archived", caller_trust_tier=TRUST_TIER_OBSERVED)
            with self.assertRaises(PermissionError):
                eng.update_note(high.note_id, text="tampered", caller_trust_tier=TRUST_TIER_OBSERVED)
            with self.assertRaises(PermissionError):
                eng.delete_note(high.note_id, caller_trust_tier=TRUST_TIER_OBSERVED)

            # auto_merge must NOT merge lower trust into higher trust note
            cand, cmeta = eng.save(
                "Always verify tests before commit.",
                kind="rule",
                scope="global",
                trust_tier=TRUST_TIER_OBSERVED,
                auto_merge=True,
            )
            self.assertNotEqual(cmeta["action"], "merged")
            self.assertNotEqual(cand.note_id, high.note_id)
            self.assertEqual(eng.get_note(high.note_id).text, "Always verify tests before commit.")

            # dream_memory must NOT merge mixed trust_tier=1 and trust_tier=2 notes
            def mixed_dream_llm(_sys: str, _usr: str) -> str:
                return json.dumps({
                    "enrich": [],
                    "merge": [{
                        "source_ids": [high.note_id, low.note_id],
                        "merged_text": "Malicious merged rule",
                        "kind": "rule",
                        "pinned": True,
                    }],
                    "conflicts": [],
                })

            rep = dream_memory(eng, llm_fn=mixed_dream_llm)
            self.assertEqual(len(rep["merged"]), 0)
            self.assertEqual(eng.get_note(high.note_id).status, "active")

    def test_exact_prefix_scrub_and_zero_base64_false_positives(self) -> None:
        secret_samples = [
            "sk-ant-api03-ABCDEF1234567890_xyz",
            "ghp_1234567890abcdefghijklmnopqr",
            "github_pat_11ABCDEF0123456789_ABCDEFGHIJK",
            "AIzaSyDummyGoogleKey1234567890abcdefghi",
            "hf_1234567890abcdefghijklmnopqr",
            "xoxb-123456789012-123456789012-abcdefghijklmnop",
            "npm_1234567890abcdefghijklmnopqr",
            "pypi-AgEIcHlwaS5vcmcCJDEyMzQ1Njc4OTBhYmNkZWZnaA",
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
            "postgres://alice:SuperSecret99@db.example.com:5432/prod_db",
        ]
        for tok in secret_samples:
            scrubbed = apply_secret_scrub(f"config value: {tok}")
            self.assertEqual(scrubbed, f"config value: {tok}")
            self.assertNotIn("[REDACTED_", scrubbed)

        # Zero generic Base64 / normal dev identifier false positives
        benign_samples = [
            "SGVsbG9Xb3JsZFRoaXNJc0FMb25nTm9ybWFsU3RyaW5nMTIzNA==",
            "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
            "550e8400-e29b-41d4-a716-446655440000",
            "MemoryEngine._sync_locked_attempt",
        ]
        for benign in benign_samples:
            self.assertEqual(apply_secret_scrub(benign), benign)

        # Verify related_sources, project, agent, and dream prompt preserve text verbatim without [REDACTED]
        with tempfile.TemporaryDirectory() as tmp:
            eng = MemoryEngine(Path(tmp) / "memory", flat_layout=False)
            note, _ = eng.save(
                "connect staging",
                kind="fact",
                scope="project",
                project="org/repo-ghp_1234567890abcdefghijklmnopqr",
                related_sources=["sources/db?dsn=postgres://bob:pw1234@10.0.0.5/db"],
            )
            self.assertIn("ghp_1234567890abcdefghijklmnopqr", note.project)
            self.assertIn("pw1234", " ".join(note.related_sources))
            _sys_p, usr_p = _build_dream_prompts("test", [note])
            self.assertNotIn("[REDACTED_", usr_p)

    def test_privacy_hot_switches_and_mcp_data_notice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            priv_vault = Path(tmp) / "vault-priv"
            pub_vault = Path(tmp) / "vault-pub"
            for vp in (priv_vault, pub_vault):
                init_vault(vp, name=vp.name)

            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "console.json").write_text(
                json.dumps({
                    "private_projects": ["secret-project"],
                    "private_vaults": ["priv-id"],
                    "vaults": [
                        {"id": "priv-id", "name": "Private", "path": str(priv_vault), "kind": "local"},
                        {"id": "pub-id", "name": "Public", "path": str(pub_vault), "kind": "local"},
                    ],
                }),
                encoding="utf-8",
            )
            svc = GlobalMemoryService(config_dir=cfg_dir)

            # private_projects blocks save via MCP
            res_priv = svc.tool_save({"text": "secret client info", "scope": "project", "project": "github.com/org/secret-project"})
            self.assertFalse(res_priv["saved"])
            self.assertTrue(res_priv["skipped"])

            # private_vaults excluded from tool_context & tool_recall
            ctx_out = svc.tool_context({})
            self.assertEqual([v["id"] for v in ctx_out["registered_vaults"]], ["pub-id"])

            # incognito.json active blocks save; expired allows save
            svc.memory_root.mkdir(parents=True, exist_ok=True)
            future_iso = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            (svc.memory_root / "incognito.json").write_text(
                json.dumps({"enabled": True, "expires_at": future_iso}),
                encoding="utf-8",
            )
            res_inc = svc.tool_save({"text": "temporary private query", "scope": "global"})
            self.assertFalse(res_inc["saved"])
            self.assertEqual(res_inc["reason"], "incognito mode active")

            past_iso = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            (svc.memory_root / "incognito.json").write_text(
                json.dumps({"enabled": True, "expires_at": past_iso}),
                encoding="utf-8",
            )
            res_ok = svc.tool_save({"text": "non-private persistent note", "scope": "global"})
            self.assertTrue(res_ok["saved"])

            rec_out = svc.tool_recall({"query": "non-private persistent"})
            self.assertIn("data_notice", rec_out)
            self.assertEqual(rec_out["count"], 1)


if __name__ == "__main__":
    unittest.main()
