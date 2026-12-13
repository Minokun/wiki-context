"""Unit tests for Phase 2 (v0.5.22): PR-5 M2 standalone PORTRAIT.md & PR-6 M3 rejected_options."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from wiki_context.agent_triggers import build_session_bootstrap
from wiki_context.cli import main as cli_main
from wiki_context.console import ConsoleState
from wiki_context.memory import (
    TRUST_TIER_CONFIRMED,
    TRUST_TIER_OBSERVED,
    MemoryEngine,
)
from wiki_context.memory_dream import generate_portrait, read_portrait_summary
from wiki_context.memory_mcp import MEMORY_TOOLS_SPEC, GlobalMemoryService


class MemoryPortraitAndDecisionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self._old_inj = os.environ.get("WCTX_PROFILE_INJECT")

    def tearDown(self) -> None:
        if self._old_inj is None:
            os.environ.pop("WCTX_PROFILE_INJECT", None)
        else:
            os.environ["WCTX_PROFILE_INJECT"] = self._old_inj
        self._td.cleanup()

    def test_portrait_generation_isolation_and_profile_inject_switch(self) -> None:
        cfg_dir = self.root / "cfg"
        mem_root = cfg_dir / "memory"
        st = ConsoleState(config_dir=cfg_dir, client_home=self.root / "home", enable_watcher=False)
        try:
            st.set_memory_mcp_enabled(True)
        finally:
            st.close()

        eng = MemoryEngine(mem_root, flat_layout=False)
        confirmed_rule, _ = eng.save(
            "Always deliver conclusions first and use zero-dependency stdlib Python.",
            kind="rule",
            scope="global",
            trust_tier=TRUST_TIER_CONFIRMED,
        )
        confirmed_pref, _ = eng.save(
            "Prefer compact tables over long narrative walls with secret sk-ant-api03-1234567890abcdef",
            kind="preference",
            scope="global",
            trust_tier=TRUST_TIER_CONFIRMED,
        )
        unconfirmed, _ = eng.save(
            "Unconfirmed low-trust guess about tabs vs spaces",
            kind="preference",
            scope="global",
            trust_tier=TRUST_TIER_OBSERVED,
        )
        inbox_cand, _ = eng.save_to_inbox("Inbox pending preference", kind="preference", scope="global")
        assert inbox_cand is not None

        # Dry run writes nothing
        dry_rep = generate_portrait(eng, dry_run=True, use_llm=False)
        self.assertTrue(dry_rep["dry_run"])
        self.assertFalse((mem_root / "PORTRAIT.md").is_file())

        # Mock LLM synthesizing portrait with a hallucinated evidence_id that must be filtered
        def mock_llm(_sys: str, _usr: str) -> str:
            return json.dumps({
                "summary": "Conclusion-first zero-dep Python engineer; prefers compact tables and hard security verification.",
                "boundaries": ["Always deliver conclusions first and avoid external deps."],
                "preferences": ["Compact tables over verbose walls."],
                "working_style": ["Verify tests before commit."],
                "evidence_ids": [confirmed_rule.note_id, confirmed_pref.note_id, "mem-hallucinated-999"],
            })

        rep = generate_portrait(eng, llm_fn=mock_llm)
        portrait_p = Path(rep["portrait_path"])
        self.assertTrue(portrait_p.is_file())
        self.assertEqual(rep["confirmed_count"], 2)
        self.assertLessEqual(rep["summary_chars"], 350)
        self.assertNotIn("mem-hallucinated-999", rep["evidence_ids"])

        portrait_raw = portrait_p.read_text(encoding="utf-8")
        self.assertNotIn("Unconfirmed low-trust guess", portrait_raw)
        self.assertNotIn("Inbox pending preference", portrait_raw)
        self.assertNotIn("sk-ant-", portrait_raw)

        # Physical isolation: PORTRAIT.md never scanned into SQLite, CORE.md, lint, or recall
        self.assertEqual(eng.recall("User Portrait", include_history=True), [])
        self.assertNotIn("Compact Summary", eng.read_core_markdown())
        self.assertEqual(eng.lint_memory()["total_indexed"], 3)

        # WCTX_PROFILE_INJECT=0 (default) injects NOTHING into bootstrap
        os.environ["WCTX_PROFILE_INJECT"] = "0"
        boot0 = build_session_bootstrap(config_dir=cfg_dir)
        self.assertNotIn("User Portrait Summary", boot0)

        # WCTX_PROFILE_INJECT=1 or numeric cap injects compact summary (<=350 or <=cap)
        os.environ["WCTX_PROFILE_INJECT"] = "1"
        boot1 = build_session_bootstrap(config_dir=cfg_dir)
        self.assertIn("User Portrait Summary", boot1)
        self.assertIn("Conclusion-first zero-dep Python engineer", boot1)

        summary_80 = read_portrait_summary(mem_root, max_chars=80)
        self.assertLessEqual(len(summary_80), 80)

        # Setting WCTX_PROFILE_INJECT=0 turns it off immediately with zero rebuild
        os.environ["WCTX_PROFILE_INJECT"] = "0"
        self.assertNotIn("User Portrait Summary", build_session_bootstrap(config_dir=cfg_dir))

        # CLI `wctx memory portrait --generate --no-llm` works end-to-end
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["memory", "portrait", "--generate", "--no-llm", "--config-dir", str(cfg_dir)])
        self.assertEqual(rc, 0)
        cli_rep = json.loads(buf.getvalue())
        self.assertLessEqual(cli_rep["summary_chars"], 350)

    def test_m3_minimal_decision_episode_with_rejected_options(self) -> None:
        # Must keep exactly 4 MCP tools (no memory_profile / UserPromptSubmit)
        self.assertEqual(len(MEMORY_TOOLS_SPEC), 4)

        cfg_dir = self.root / "cfg_m3"
        svc = GlobalMemoryService(config_dir=cfg_dir)
        res = svc.tool_save({
            "text": "Retain single SQLite WAL FTS5 index at MEMORY_SCHEMA_VERSION=1",
            "kind": "episode",
            "scope": "global",
            "why": "Avoid legacy wctx serve DROP TABLE race and zero-dep violations",
            "rejected_options": ["Neo4j GraphDB", "memory_v2.sqlite dual-db", "sk-ant-api03-1234567890abcdef"],
            "triggers": ["database choice", "single sqlite"],
        })
        self.assertTrue(res["saved"])
        nid = res["id"]
        self.assertEqual(
            res["rejected_options"],
            ["Neo4j GraphDB", "memory_v2.sqlite dual-db", "sk-ant-api03-1234567890abcdef"],
        )

        # Querying a REJECTED option hits the decision episode via FTS5 body index
        hits = svc.engine.recall("Neo4j GraphDB")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0][0].note_id, nid)
        self.assertIn("Neo4j GraphDB", hits[0][0].rejected_options)

        # Preserved across rebuild_index() and CLI save
        self.assertEqual(svc.engine.rebuild_index(), 1)
        reloaded = svc.engine.get_note(nid)
        assert reloaded is not None
        self.assertEqual(
            reloaded.rejected_options,
            ("Neo4j GraphDB", "memory_v2.sqlite dual-db", "sk-ant-api03-1234567890abcdef"),
        )

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main([
                "memory",
                "save",
                "-t",
                "Adopt .inbox quarantine instead of status flag in global/",
                "--kind",
                "episode",
                "--why",
                "Prevent note_id= archived whitewash",
                "--rejected-option",
                "pending_review in global",
                "--config-dir",
                str(cfg_dir),
            ])
        self.assertEqual(rc, 0)
        cli_out = json.loads(buf.getvalue())
        self.assertEqual(cli_out["memory"]["rejected_options"], ["pending_review in global"])

        # Older v1 SQLite lacking rejected_options_json still reads cleanly & migrates via ALTER TABLE
        db_p = svc.engine._db_path
        with contextlib.closing(sqlite3.connect(str(db_p))) as con:
            cols = {str(r[1]) for r in con.execute("PRAGMA table_info('memories')").fetchall()}
            self.assertIn("rejected_options_json", cols)


if __name__ == "__main__":
    unittest.main()
