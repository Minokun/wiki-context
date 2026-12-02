"""Regression tests for wiki-context v0.5.18 retrieval and packing improvements."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from wiki_context.context import ContextPackEngine, SynonymBook, build_query_plan
from wiki_context.scaffold import init_vault
from wiki_context.search import BM25Index
from wiki_context.sync import sync_vault


class RetrievalImprovementsV0518Test(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="wctx-v0518-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_iso_timestamp_shards_skipped_while_numeric_codes_preserved(self) -> None:
        q_iso = "What happened on 2023-10-20T12:00:00+00:00?"
        plan_iso = build_query_plan(q_iso)
        labels_iso = {lbl.lower() for lbl, _ in plan_iso.core_concepts}
        self.assertNotIn("2023-10-20t12", labels_iso)
        self.assertNotIn("00+00", labels_iso)

        q_code = "Check module 12-34 specifications."
        plan_code = build_query_plan(q_code)
        labels_code = {lbl.lower() for lbl, _ in plan_code.core_concepts}
        self.assertIn("12-34", labels_code)

    def test_window_scoring_word_boundary_and_single_char_noise(self) -> None:
        plan = build_query_plan("ai policy")
        plan.weighted_tokens["a"] = 1.5
        plan.weighted_tokens["s"] = 1.2
        plan.weighted_tokens["2"] = 1.0

        tok_val = ContextPackEngine._build_window_tok_vals(plan, None, "")
        self.assertNotIn("a", tok_val)
        self.assertNotIn("s", tok_val)
        self.assertIn("2", tok_val)
        self.assertIn("ai", tok_val)

        lines = [
            "The chairman said details remain confidential.",
            "Our AI team updated the policy draft.",
        ]
        line_tok_sets, _ = ContextPackEngine._score_document_lines(lines, tok_val)
        self.assertNotIn("ai", line_tok_sets[0])
        self.assertEqual(line_tok_sets[1], {"ai", "policy"})

    def test_calendar_year_tier_b_and_acl_safety(self) -> None:
        vdir = self.root / "vault_year"
        init_vault(str(vdir), name="YearKB", layout="en", dry_run=False)
        (vdir / "sources" / "events.md").write_text(
            "# Events\n\nThe summit in 2023 focused on climate policy.\n",
            encoding="utf-8",
        )
        sync_vault(str(vdir), rebuild=True)

        idx = BM25Index(vdir)
        dummy = type("Dummy", (), {"synonym_book": SynonymBook(None)})()
        try:
            plan = build_query_plan("Which policy did Summit announce in 2023 and 1999?")
            # Suppose packed snippet only contains "summit" and "policy", omitting years
            packed_text = "summit climate policy overview"

            tier_a, tier_b = ContextPackEngine._classify_missing_concepts(
                dummy,
                plan,
                packed_text,
                index=idx,
                vault_gap_only_en=True,
                top_l2_score=10.0,
                allow_vocab_lookup=True,
            )
            self.assertIn("2023", tier_b)
            self.assertNotIn("2023", tier_a)
            self.assertIn("1999", tier_a)

            # Restricted ACL must NOT oracle-lookup vocab df
            tier_a_acl, tier_b_acl = ContextPackEngine._classify_missing_concepts(
                dummy,
                plan,
                packed_text,
                index=idx,
                vault_gap_only_en=True,
                top_l2_score=10.0,
                allow_vocab_lookup=False,
            )
            self.assertIn("2023", tier_a_acl)
            self.assertEqual(tier_b_acl, [])
        finally:
            idx.close()

    def test_idf_weighted_dist_groups_coverage_sqlite_and_memory_parity(self) -> None:
        vdir = self.root / "vault_idf"
        init_vault(str(vdir), name="IdfKB", layout="en", dry_run=False)
        src = vdir / "sources"
        for i in range(8):
            (src / f"common_{i}.md").write_text(
                f"# Common {i}\n\nGeneral overview and report notes alpha beta {i}.\n",
                encoding="utf-8",
            )
        # Doc A hits only two higher-df query words ("overview", "report")
        (src / "doc_common_hit.md").write_text(
            "# Note\n\nThis overview report summarizes general findings.\n",
            encoding="utf-8",
        )
        # Doc B hits the rare distinctive term ("superconductor") plus "overview"
        (src / "doc_rare_hit.md").write_text(
            "# Discovery\n\nThis overview details superconductor fabrication.\n",
            encoding="utf-8",
        )
        sync_vault(str(vdir), rebuild=True)

        idx_sql = BM25Index(vdir, backend="sqlite")
        idx_mem = BM25Index(vdir, backend="memory")
        try:
            q_weights = {"overview": 1.0, "report": 1.0, "superconductor": 1.0}
            groups = [{"overview"}, {"report"}, {"superconductor"}]
            hits_sql = idx_sql.search_weighted(q_weights, groups, k=5, max_per_source=1)
            hits_mem = idx_mem.search_weighted(q_weights, groups, k=5, max_per_source=1)
            self.assertGreaterEqual(len(hits_sql), 1)
            self.assertGreaterEqual(len(hits_mem), 1)
            self.assertIn("doc_rare_hit.md", hits_sql[0]["source"])
            self.assertIn("doc_rare_hit.md", hits_mem[0]["source"])
        finally:
            idx_sql.close()
            idx_mem.close()


if __name__ == "__main__":
    unittest.main()
