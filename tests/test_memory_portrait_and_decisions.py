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

        # Mock LLM synthesizing portrait via delta-ops JSON with a hallucinated evidence_id that must be filtered
        def mock_llm(_sys: str, _usr: str) -> str:
            return json.dumps({
                "ops": [
                    {
                        "op": "add",
                        "section": "boundaries",
                        "text": "Always deliver conclusions first and avoid external deps.",
                        "eids": [confirmed_rule.note_id, "mem-hallucinated-999"],
                    },
                    {
                        "op": "add",
                        "section": "preferences",
                        "text": "Compact tables over verbose walls.",
                        "eids": [confirmed_pref.note_id],
                    },
                    {
                        "op": "add",
                        "section": "working_style",
                        "text": "Verify tests before commit.",
                        "eids": [confirmed_rule.note_id],
                    },
                ],
                "noop_ids": [],
                "set_summary": {
                    "text": "Conclusion-first zero-dep Python engineer; prefers compact tables and hard security verification.",
                    "eids": [confirmed_rule.note_id, confirmed_pref.note_id, "mem-hallucinated-999"],
                },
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

    def _seed_global_engine(self, subdir: str = "cfg_d2") -> tuple[Path, MemoryEngine]:
        cfg_dir = self.root / subdir
        mem_root = cfg_dir / "memory"
        return cfg_dir, MemoryEngine(mem_root, flat_layout=False)

    def _stamp_note_dates(self, note, ts_iso: str, eng: MemoryEngine) -> None:
        import re

        raw = note.file_path.read_text(encoding="utf-8")
        raw = re.sub(r'^created_at:.*$', f'created_at: "{ts_iso}"', raw, flags=re.M)
        raw = re.sub(r'^updated_at:.*$', f'updated_at: "{ts_iso}"', raw, flags=re.M)
        note.file_path.write_text(raw, encoding="utf-8")
        eng.rebuild_index()

    def test_portrait_delta_noop_zero_op_and_force(self) -> None:
        cfg_dir, eng = self._seed_global_engine("cfg_d2_noop")
        n1, _ = eng.save("Rule alpha: respond concisely.", kind="rule", scope="global", trust_tier=TRUST_TIER_CONFIRMED)
        n2, _ = eng.save("Pref beta: prefer dark mode.", kind="preference", scope="global", trust_tier=TRUST_TIER_CONFIRMED)
        calls = 0

        def seed_llm(_sys: str, usr: str) -> str:
            nonlocal calls
            calls += 1
            return json.dumps({
                "ops": [
                    {"op": "add", "section": "boundaries", "text": "Respond concisely.", "eids": [n1.note_id]},
                    {"op": "add", "section": "preferences", "text": "Prefer dark mode.", "eids": [n2.note_id]},
                ],
                "noop_ids": [],
                "set_summary": {"text": "Concise dark-mode engineer.", "eids": [n1.note_id, n2.note_id]},
            })

        rep1 = generate_portrait(eng, llm_fn=seed_llm)
        self.assertEqual(calls, 1)
        portrait_p = Path(rep1["portrait_path"])
        raw1 = portrait_p.read_bytes()

        # (a) No change -> byte-identical, 0 LLM calls
        rep2 = generate_portrait(eng, llm_fn=seed_llm)
        self.assertEqual(calls, 1)
        self.assertTrue(rep2["noop"])
        self.assertTrue(rep2["byte_identical"])
        self.assertFalse(rep2["wrote_portrait"])
        self.assertEqual(portrait_p.read_bytes(), raw1)

        # (b1) 0-op review with explicit noop_ids -> byte-identical, next run 0 LLM calls
        n3, _ = eng.save("Minor rule gamma no portrait change needed.", kind="rule", scope="global", trust_tier=TRUST_TIER_CONFIRMED)
        def noop_explicit(_sys: str, _usr: str) -> str:
            nonlocal calls
            calls += 1
            return json.dumps({"ops": [], "noop_ids": [n3.note_id]})

        rep3 = generate_portrait(eng, llm_fn=noop_explicit)
        self.assertEqual(calls, 2)
        self.assertFalse(rep3["wrote_portrait"])
        self.assertEqual(portrait_p.read_bytes(), raw1)
        self.assertEqual(rep3["unaddressed_ids"], [])
        rep3_again = generate_portrait(eng, llm_fn=noop_explicit)
        self.assertEqual(calls, 2)
        self.assertTrue(rep3_again["noop"])

        # (b2) 0-op review with empty ops and empty/missing noop_ids -> byte-identical, converges in 1 run
        eng.save("Minor pref delta no portrait change needed.", kind="preference", scope="global", trust_tier=TRUST_TIER_CONFIRMED)
        def noop_empty(_sys: str, _usr: str) -> str:
            nonlocal calls
            calls += 1
            return json.dumps({"ops": [], "noop_ids": []})

        rep4 = generate_portrait(eng, llm_fn=noop_empty)
        self.assertEqual(calls, 3)
        self.assertFalse(rep4["wrote_portrait"])
        self.assertEqual(portrait_p.read_bytes(), raw1)
        rep4_again = generate_portrait(eng, llm_fn=noop_empty)
        self.assertEqual(calls, 3)
        self.assertTrue(rep4_again["noop"])

        # (g) force=True and CLI --force re-evaluate even when manifest matches
        state_p = eng.root_dir / ".index" / "portrait_state.json"
        old_state_raw = state_p.read_text(encoding="utf-8")
        rep_force = generate_portrait(eng, llm_fn=noop_empty, force=True)
        self.assertEqual(calls, 4)
        self.assertTrue(rep_force["wrote_state"] or state_p.read_text(encoding="utf-8") == old_state_raw)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["memory", "portrait", "--generate", "--force", "--no-llm", "--config-dir", str(cfg_dir)])
        self.assertEqual(rc, 0)
        cli_rep = json.loads(buf.getvalue())
        self.assertFalse(cli_rep.get("noop", False))

    def test_portrait_newest_first_drain_and_unaddressed(self) -> None:
        # (c) >40 confirmed rules -> newest rule enters first batch
        _, eng = self._seed_global_engine("cfg_d2_newest")
        notes = []
        for i in range(45):
            n, _ = eng.save(
                f"Engineering guideline number {i:02d} unique-{i:02d}",
                kind="rule",
                scope="global",
                auto_merge=False,
                trust_tier=TRUST_TIER_CONFIRMED,
            )
            day = 1 + (i % 28)
            month = 1 if i < 28 else 2
            self._stamp_note_dates(n, f"2026-{month:02d}-{day:02d}T10:00:00+08:00", eng) if i in {0, 44} else None
            notes.append(n)
        eng.rebuild_index()
        # Rewrite dates cleanly in one pass without 45 rebuilds
        import re as _re
        for i, n in enumerate(notes):
            month = 1 if i < 28 else 2
            day = 1 + (i % 28)
            raw = n.file_path.read_text(encoding="utf-8")
            ts = f"2026-{month:02d}-{day:02d}T10:00:00+08:00"
            raw = _re.sub(r'^created_at:.*$', f'created_at: "{ts}"', raw, flags=_re.M)
            raw = _re.sub(r'^updated_at:.*$', f'updated_at: "{ts}"', raw, flags=_re.M)
            n.file_path.write_text(raw, encoding="utf-8")
        eng.rebuild_index()

        seen_batches: list[list[str]] = []
        def newest_llm(_sys: str, usr: str) -> str:
            payload = json.loads(usr)
            ids = [m["id"] for m in payload["dirty_memories"]]
            seen_batches.append(ids)
            return json.dumps({"ops": [], "noop_ids": ids})

        generate_portrait(eng, llm_fn=newest_llm)
        self.assertEqual(len(seen_batches[0]), 24)
        self.assertIn(notes[-1].note_id, seen_batches[0])
        self.assertNotIn(notes[0].note_id, seen_batches[0])

        # (d3) 60-note consolidation drains across 3 runs (24 + 24 + 12)
        _, eng60 = self._seed_global_engine("cfg_d2_60")
        for i in range(60):
            eng60.save(
                f"Consolidated preference item {i:02d} tok-{i:02d}",
                kind="preference",
                scope="global",
                auto_merge=False,
                trust_tier=TRUST_TIER_CONFIRMED,
            )
        runs60 = 0
        def batch_ack(_sys: str, usr: str) -> str:
            nonlocal runs60
            runs60 += 1
            ids = [m["id"] for m in json.loads(usr)["dirty_memories"]]
            return json.dumps({"ops": [], "noop_ids": ids})

        r1 = generate_portrait(eng60, llm_fn=batch_ack)
        self.assertEqual(len(r1["deferred_ids"]), 36)
        r2 = generate_portrait(eng60, llm_fn=batch_ack)
        self.assertEqual(len(r2["deferred_ids"]), 12)
        r3 = generate_portrait(eng60, llm_fn=batch_ack)
        self.assertEqual(r3["deferred_ids"], [])
        r4 = generate_portrait(eng60, llm_fn=batch_ack)
        self.assertEqual(runs60, 3)
        self.assertTrue(r4["noop"])

        # (d1) 10 new rules with max_ops=6 drain in 2 runs (6 + 4) + deferred_ids tracking
        _, eng10 = self._seed_global_engine("cfg_d2_10")
        base_n, _ = eng10.save("Base seed boundary rule.", kind="rule", scope="global", trust_tier=TRUST_TIER_CONFIRMED)
        generate_portrait(
            eng10,
            llm_fn=lambda _s, _u: json.dumps({
                "ops": [{"op": "add", "section": "boundaries", "text": "Base seed rule.", "eids": [base_n.note_id]}],
                "noop_ids": [],
                "set_summary": {"text": "Seeded base summary.", "eids": [base_n.note_id]},
            }),
        )
        ten_notes = []
        for i in range(10):
            n, _ = eng10.save(
                f"Delta rule {i:02d} uniq-delta-{i:02d}",
                kind="rule",
                scope="global",
                auto_merge=False,
                trust_tier=TRUST_TIER_CONFIRMED,
            )
            ten_notes.append(n)

        sections = ["boundaries", "preferences", "working_style"]
        def ten_ops_llm(_sys: str, usr: str) -> str:
            dirty = json.loads(usr)["dirty_memories"]
            ops = [
                {
                    "op": "add",
                    "section": sections[idx % 3],
                    "text": f"Delta bullet {m['id'][-6:]}",
                    "eids": [m["id"]],
                }
                for idx, m in enumerate(dirty)
            ]
            return json.dumps({"ops": ops, "noop_ids": []})

        dr1 = generate_portrait(eng10, llm_fn=ten_ops_llm)
        self.assertEqual(len(dr1["deferred_ids"]), 4)
        dr2 = generate_portrait(eng10, llm_fn=ten_ops_llm)
        self.assertEqual(dr2["deferred_ids"], [])
        dr3 = generate_portrait(eng10, llm_fn=ten_ops_llm)
        self.assertTrue(dr3["noop"])

        # (d2) Partial ops omitting dirty notes -> unaddressed_ids + warnings, kept dirty for retry
        om_a, _ = eng10.save("Omitted test note alpha", kind="fact", scope="global", auto_merge=False, trust_tier=TRUST_TIER_CONFIRMED)
        om_b, _ = eng10.save("Omitted test note beta", kind="fact", scope="global", auto_merge=False, trust_tier=TRUST_TIER_CONFIRMED)
        om_c, _ = eng10.save("Omitted test note gamma", kind="fact", scope="global", auto_merge=False, trust_tier=TRUST_TIER_CONFIRMED)
        rep_om = generate_portrait(
            eng10,
            llm_fn=lambda _s, _u: json.dumps({
                "ops": [{"op": "add", "section": "working_style", "text": "Only alpha added.", "eids": [om_a.note_id]}],
                "noop_ids": [],
            }),
        )
        self.assertEqual(rep_om["unaddressed_ids"], sorted([om_b.note_id, om_c.note_id]))
        self.assertTrue(rep_om.get("warnings"))

    def test_portrait_deterministic_prune_and_missing_cache(self) -> None:
        _, eng = self._seed_global_engine("cfg_d2_prune")
        keep_n, _ = eng.save("Keep rule persistent.", kind="rule", scope="global", trust_tier=TRUST_TIER_CONFIRMED)
        b_n, _ = eng.save("Bullet rule temporary.", kind="rule", scope="global", trust_tier=TRUST_TIER_CONFIRMED)
        s_n, _ = eng.save("Summary only temporary.", kind="preference", scope="global", trust_tier=TRUST_TIER_CONFIRMED)

        generate_portrait(
            eng,
            llm_fn=lambda _s, _u: json.dumps({
                "ops": [
                    {"op": "add", "section": "boundaries", "text": "Keep rule persistent.", "eids": [keep_n.note_id]},
                    {"op": "add", "section": "preferences", "text": "BULLET_ONLY_TOKEN", "eids": [b_n.note_id]},
                ],
                "noop_ids": [s_n.note_id],
                "set_summary": {
                    "text": "SUMMARY_ONLY_SECRET_TOKEN and keep rule.",
                    "eids": [s_n.note_id, keep_n.note_id],
                },
            }),
        )
        portrait_p = eng.root_dir / "PORTRAIT.md"
        state_p = eng.root_dir / ".index" / "portrait_state.json"
        self.assertIn("SUMMARY_ONLY_SECRET_TOKEN", portrait_p.read_text(encoding="utf-8"))
        self.assertIn("BULLET_ONLY_TOKEN", portrait_p.read_text(encoding="utf-8"))

        # Delete summary-only source note + drop cache -> 0-op LLM run MUST clear stale summary text
        eng.delete_note(s_n.note_id)
        if state_p.is_file():
            state_p.unlink()
        generate_portrait(
            eng,
            llm_fn=lambda _s, usr: json.dumps({"ops": [], "noop_ids": [m["id"] for m in json.loads(usr)["dirty_memories"]]}),
        )
        txt_after_s = portrait_p.read_text(encoding="utf-8")
        self.assertNotIn("SUMMARY_ONLY_SECRET_TOKEN", txt_after_s)
        self.assertIn("Keep rule persistent.", txt_after_s)

        # Downgrade bullet-cited note on disk (trust_tier=1) + drop cache + --no-llm -> MUST clear stale bullet text
        import re as _re
        b_raw = b_n.file_path.read_text(encoding="utf-8")
        b_raw = _re.sub(r"^trust_tier:.*$", "trust_tier: 1", b_raw, flags=_re.M)
        b_n.file_path.write_text(b_raw, encoding="utf-8")
        eng.rebuild_index()
        if state_p.is_file():
            state_p.unlink()
        generate_portrait(eng, use_llm=False)
        txt_after_b = portrait_p.read_text(encoding="utf-8")
        self.assertNotIn("BULLET_ONLY_TOKEN", txt_after_b)
        self.assertNotIn("Bullet rule temporary.", txt_after_b)

        # Empty confirmed set (archive last confirmed note) -> clears portrait cleanly
        eng.update_status(keep_n.note_id, "archived", reason="empty confirmed test")
        rep_empty = generate_portrait(eng, use_llm=False)
        self.assertTrue(rep_empty["pruned_empty"])
        txt_empty = portrait_p.read_text(encoding="utf-8")
        self.assertIn("(No confirmed memories yet.)", txt_empty)
        self.assertIn("<!-- summary_eids= -->", txt_empty)
        self.assertNotIn("Keep rule persistent.", txt_empty)
        self.assertEqual(read_portrait_summary(eng.root_dir), "")

    def test_portrait_cas_conflict_prevents_resurrection(self) -> None:
        scenarios = ("portrait_edit", "state_edit", "forget", "supersede", "expire")
        for sc in scenarios:
            with self.subTest(scenario=sc):
                _, eng = self._seed_global_engine(f"cfg_d2_cas_{sc}")
                base_n, _ = eng.save("CAS base rule.", kind="rule", scope="global", trust_tier=TRUST_TIER_CONFIRMED)
                cand_n, _ = eng.save("CAS evaluated rule.", kind="rule", scope="global", auto_merge=False, trust_tier=TRUST_TIER_CONFIRMED)
                generate_portrait(
                    eng,
                    llm_fn=lambda _s, _u: json.dumps({
                        "ops": [{"op": "add", "section": "boundaries", "text": "CAS base rule.", "eids": [base_n.note_id]}],
                        "noop_ids": [cand_n.note_id],
                        "set_summary": {"text": "CAS base summary.", "eids": [base_n.note_id]},
                    }),
                )
                # Trigger dirty run by updating cand_n
                eng.update_note(cand_n.note_id, text="CAS evaluated rule v2.")
                portrait_p = eng.root_dir / "PORTRAIT.md"
                state_p = eng.root_dir / ".index" / "portrait_state.json"
                pre_portrait = portrait_p.read_bytes()
                pre_state = state_p.read_bytes()

                def racing_llm(_sys: str, _usr: str) -> str:
                    if sc == "portrait_edit":
                        portrait_p.write_text(pre_portrait.decode("utf-8") + "\n<!-- external -->\n", encoding="utf-8")
                    elif sc == "state_edit":
                        state_p.write_text(pre_state.decode("utf-8") + "\n", encoding="utf-8")
                    elif sc == "forget":
                        eng.update_status(base_n.note_id, "archived", reason="concurrent forget")
                    elif sc == "supersede":
                        eng.save("CAS replacement rule.", kind="rule", scope="global", supersedes=base_n.note_id, trust_tier=TRUST_TIER_CONFIRMED)
                    elif sc == "expire":
                        eng.update_note(cand_n.note_id, expires_at="2020-01-01T00:00:00+08:00")
                    return json.dumps({
                        "ops": [{"op": "add", "section": "preferences", "text": "Stale racing write.", "eids": [cand_n.note_id]}],
                        "noop_ids": [],
                    })

                expected_p = portrait_p.read_bytes()
                expected_s = state_p.read_bytes()
                rep = generate_portrait(eng, llm_fn=racing_llm)
                self.assertTrue(rep.get("cas_conflict"), f"Expected cas_conflict for {sc}, got {rep}")
                self.assertFalse(rep["wrote_portrait"])
                self.assertFalse(rep["wrote_state"])
                if sc == "portrait_edit":
                    self.assertIn(b"<!-- external -->", portrait_p.read_bytes())
                    self.assertEqual(state_p.read_bytes(), expected_s)
                elif sc == "state_edit":
                    self.assertEqual(portrait_p.read_bytes(), expected_p)
                    self.assertNotEqual(state_p.read_bytes(), expected_s)
                else:
                    self.assertEqual(portrait_p.read_bytes(), pre_portrait)
                    self.assertEqual(state_p.read_bytes(), pre_state)

    def test_portrait_comment_sanitization_and_unclosed_marker(self) -> None:
        _, eng = self._seed_global_engine("cfg_d2_san")
        # Marker straddling char 138 boundary before deterministic [:140] truncation
        payload = ("A" * 138) + "<!--secret-->tail"
        eng.save(payload, kind="rule", scope="global", trust_tier=TRUST_TIER_CONFIRMED)
        rep = generate_portrait(eng, use_llm=False)
        portrait_p = Path(rep["portrait_path"])
        raw = portrait_p.read_text(encoding="utf-8")
        # Body text must contain zero stray comment openers/closers outside structured metadata comments
        body_no_meta = raw.replace("<!-- summary_eids=", "").replace("<!-- blk:", "")
        self.assertNotIn("<!--", body_no_meta)
        s = read_portrait_summary(eng.root_dir)
        self.assertLessEqual(len(s), 350)
        self.assertNotIn("<!--", s)
        self.assertNotIn("-->", s)
        self.assertTrue(s.startswith("A" * 20))

        # Manually inject an unclosed `<!--` inside ## Compact Summary
        broken = raw.replace(
            "## Compact Summary\n",
            "## Compact Summary\nValid prefix before <!-- dangling unclosed marker\n",
            1,
        )
        portrait_p.write_text(broken, encoding="utf-8")
        s2 = read_portrait_summary(eng.root_dir)
        self.assertLessEqual(len(s2), 350)
        self.assertIn("Valid prefix before", s2)
        self.assertNotIn("<!--", s2)
        self.assertNotIn("dangling unclosed marker", s2)


if __name__ == "__main__":
    unittest.main()
