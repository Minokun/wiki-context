"""Regression & invariant tests for v0.5.13 Phase 1 (small-corpus min_ratio, Tier B co-occurrence, complex All@8, P2-2 bridge hints)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
for p in (str(ROOT), str(SRC)):
    if p not in sys.path:
        sys.path.insert(0, p)

from tests.test_citation_line_range import _walk_label  # noqa: E402
from wiki_context.context import PrefixACLPolicy, Principal  # noqa: E402
from wiki_context.mcp_server import KBService  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.search import BM25Index  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


class TestV0513Phase1Enhancements(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="wctx-v0513-")
        self.root = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_1a_small_corpus_idf_distortion_preserves_siblings_and_drops_zero_noise(self) -> None:
        # Case 1: 3-doc tiny vault (tests relaxed short_doc_mode >= 2)
        v3 = self.root / "tiny3"
        init_vault(v3, name="Tiny3KB", layout="en")
        (v3 / "sources" / "doc_a.md").write_text(
            "Maurice Roche, 4th Baron Fermoy was born on 15 May 1885 in London and served in Parliament.\n",
            encoding="utf-8",
        )
        (v3 / "sources" / "doc_b.md").write_text(
            "Maurice Roche, 4th Baron Fermoy birth date 22 October 1900 in Dublin according to an error log.\n",
            encoding="utf-8",
        )
        (v3 / "sources" / "doc_c.md").write_text(
            "1885-1955 Maurice Roche birth records and genealogy index entry.\n",
            encoding="utf-8",
        )
        sync_vault(v3)
        svc3 = KBService(v3)
        try:
            out3 = svc3.tool_context({"question": "What is the birth date of Maurice Roche?", "max_tokens": 3500})
            srcs3 = {h["source"] for h in out3["primary_hits"]}
            self.assertEqual(srcs3, {"sources/doc_a.md", "sources/doc_b.md", "sources/doc_c.md"})
        finally:
            svc3.close()

        # Case 2: 6-doc RAMDocs-style vault with extreme rare-token IDF skew + 1 totally unrelated noise doc
        v6 = self.root / "tiny6"
        init_vault(v6, name="Tiny6KB", layout="en")
        (v6 / "sources" / "d0.md").write_text(
            "Louis Alexandre de Bourbon, Comte de Toulouse died at Rambouillet on 1 December 1737.\n",
            encoding="utf-8",
        )
        (v6 / "sources" / "d1.md").write_text(
            "Louis Alexandre, Comte de Toulouse passed away peacefully on 1 December 1737 in France.\n",
            encoding="utf-8",
        )
        (v6 / "sources" / "d2.md").write_text(
            "Historical register for Louis Alexandre de Bourbon notes death date 1 December 1737.\n",
            encoding="utf-8",
        )
        (v6 / "sources" / "d3.md").write_text(
            "Incorrect outlier pamphlet claiming Louis Alexandre died on 15 June 1745.\n",
            encoding="utf-8",
        )
        (v6 / "sources" / "d4.md").write_text(
            "Louis Alexandre de Bourbon, Comte de Toulouse — biography, died 1 December 1737.\n",
            encoding="utf-8",
        )
        # Unrelated noise doc with 0 lexical overlap with query
        (v6 / "sources" / "noise.md").write_text(
            "Navigation menu: Privacy Policy, Terms of Use, Contact Support, Sitemap.\n",
            encoding="utf-8",
        )
        sync_vault(v6)
        svc6 = KBService(v6)
        try:
            out6 = svc6.tool_context({"question": "When did Louis Alexandre die?", "max_tokens": 3500})
            srcs6 = {h["source"] for h in out6["primary_hits"]}
            also6 = {a for h in out6["primary_hits"] for a in (h.get("also_at") or ())}
            self.assertTrue({"sources/d0.md", "sources/d1.md", "sources/d2.md", "sources/d3.md"}.issubset(srcs6), srcs6)
            self.assertEqual(
                srcs6 | also6,
                {"sources/d0.md", "sources/d1.md", "sources/d2.md", "sources/d3.md", "sources/d4.md"},
            )
            self.assertNotIn("sources/noise.md", srcs6 | also6)
        finally:
            svc6.close()

    def test_1b_tier_b_cooccurrence_gating_and_restricted_acl_zero_tokens_df(self) -> None:
        vault = self.root / "tierb-vault"
        init_vault(vault, name="TierBKB", layout="en")
        (vault / "sources" / "pub").mkdir(parents=True, exist_ok=True)
        (vault / "sources" / "sec").mkdir(parents=True, exist_ok=True)

        # Two completely unrelated articles mentioning separate entities -> false-premise query must NOT get Tier B!
        (vault / "sources" / "pub" / "forbes_ai.md").write_text(
            "# Forbes Enterprise Software Report\n\nForbes analyzed cloud billing tools for startups in 2024.\n",
            encoding="utf-8",
        )
        (vault / "sources" / "pub" / "teams_update.md").write_text(
            "# Microsoft Teams Release Notes\n\nMicrosoft Teams added spatial audio and breakout room timers.\n",
            encoding="utf-8",
        )
        # Long doc where second concept is in a later section -> should trigger Tier B because same doc co-occurs
        pad = "\n".join(f"Paragraph {i}: Baseline telemetry for Zephyr Turbine Assembly." for i in range(1, 55))
        (vault / "sources" / "pub" / "zephyr_manual.md").write_text(
            "# Zephyr Turbine Manual\n\n"
            "## Section 1: Rotor Balance\n\n"
            "Zephyr Turbine rotor balance tolerance is 0.4 mm/s RMS.\n\n"
            + pad
            + "\n## Section 2: Cryogenic Bearing Seal\n\n"
            "The Cryogenic Bearing Seal requires liquid nitrogen purge before startup.\n",
            encoding="utf-8",
        )
        (vault / "sources" / "sec" / "classified_forbes.md").write_text(
            "# Classified Memo\n\nMicrosoft Teams and Forbes secret merger draft.\n",
            encoding="utf-8",
        )
        acl = PrefixACLPolicy({"readers": {"allow": ["sources/pub/**"], "deny": ["sources/sec/**"]}})
        sync_vault(vault)

        svc = KBService(vault, policy=acl)
        try:
            # 1. False-premise multi-entity query with scattered unrelated df > 0 must NOT emit misleading Tier B
            out_false = svc.tool_context({
                "question": "What did Forbes report about Microsoft Teams acquiring Slackify?",
                "max_tokens": 3500,
            })
            bn_joined = "\n".join(out_false["boundary_notes"])
            self.assertNotIn("rather than assuming absence", bn_joined)
            self.assertNotIn("Microsoft Teams", bn_joined)
            self.assertNotIn("Forbes", bn_joined)

            # 2. Same-doc co-occurring windowed concept triggers neutral Tier B
            out_win = svc.tool_context({
                "question": "In the Zephyr Turbine manual, what are the rotor balance tolerance and Cryogenic Bearing Seal requirements?",
                "max_tokens": 1600,
            })
            if "cryogenic bearing seal" not in out_win["context_markdown"].split("## 3. Gap Diagnostics")[0].lower():
                self.assertNotIn("Cryogenic Bearing Seal", out_win["missing_concepts"])
                bn_win = "\n".join(out_win["boundary_notes"])
                self.assertIn("outside this excerpt window", bn_win)
                self.assertNotIn("rather than assuming absence", bn_win)

            # 3. Restricted user must still make 0 calls to index.tokens_df()
            snap = svc._get_snapshot()
            reader = Principal(uid="r1", groups=("readers",))
            with mock.patch.object(BM25Index, "tokens_df", wraps=snap.index.tokens_df) as spy_df:
                res_acl = svc.tool_context(
                    {"question": "What did Forbes report about Microsoft Teams?"},
                    principal=reader,
                )
                self.assertEqual(spy_df.call_count, 0)
                self.assertNotIn("classified_forbes.md", json.dumps(res_acl))
        finally:
            svc.close()

    def test_1c_complex_8_slot_multifacet_bridge_hints_and_expand_hops_acl(self) -> None:
        vault = self.root / "complex-vault"
        init_vault(vault, name="ComplexKB", layout="en")
        (vault / "sources" / "pub").mkdir(parents=True, exist_ok=True)
        (vault / "sources" / "secret").mkdir(parents=True, exist_ok=True)

        # Three distinct entity docs + distractors + 1-hop bridge target (both public & denied)
        (vault / "sources" / "pub" / "alpha.md").write_text(
            "# AlphaReport\n\nAlphaCorp revenue grew 12%. See [[Project Helios]] and Orion Bridge Spec for details.\n",
            encoding="utf-8",
        )
        (vault / "sources" / "pub" / "beta.md").write_text(
            "# BetaReport\n\nBetaSystems margin reached 24% under Q3 audit.\n",
            encoding="utf-8",
        )
        (vault / "sources" / "pub" / "gamma.md").write_text(
            "# GammaReport\n\nGammaLabs deployed 400 edge nodes in Europe.\n",
            encoding="utf-8",
        )
        for i in range(1, 5):
            (vault / "sources" / "pub" / f"filler_{i}.md").write_text(
                f"# Quarterly Compare {i}\n\nAlphaCorp BetaSystems GammaLabs summary overview compare note {i}.\n",
                encoding="utf-8",
            )
        (vault / "sources" / "pub" / "helios_public.md").write_text(
            "# Project Helios\n\nProject Helios uses cryogenic waveguides rated at 77K.\n",
            encoding="utf-8",
        )
        (vault / "sources" / "secret" / "helios_secret.md").write_text(
            "# Project Helios Classified\n\nSecret Project Helios internal budget is $99M.\n",
            encoding="utf-8",
        )
        acl = PrefixACLPolicy({"readers": {"allow": ["sources/pub/**"], "deny": ["sources/secret/**"]}})
        sync_vault(vault)

        svc = KBService(vault, policy=acl)
        try:
            reader = Principal(uid="r1", groups=("readers",))
            q = "Compare the reported metrics of AlphaCorp, BetaSystems, and GammaLabs across their reports?"
            out = svc.tool_context({"question": q, "max_tokens": 4200}, principal=reader)
            self.assertEqual(out["route"], "complex")
            srcs = {h["source"] for h in out["primary_hits"]}
            self.assertTrue({"sources/pub/alpha.md", "sources/pub/beta.md", "sources/pub/gamma.md"}.issubset(srcs), srcs)
            self.assertLessEqual(len(out["primary_hits"]), 8)

            # Bridge hints verification: <=3 items, <=100 chars, renders > 🔗 outside content, _walk_label intact
            self.assertTrue(out["bridge_hints"], "expected bridge hints on complex pack")
            self.assertLessEqual(len(out["bridge_hints"]), 3)
            self.assertLessEqual(len(" / ".join(out["bridge_hints"])), 100)
            self.assertIn("> 🔗 Bridge clues:", out["context_markdown"])
            for h in out["primary_hits"]:
                mp = vault / "mirrors" / (h["source"].removeprefix("sources/") + ".md")
                mlines = mp.read_text(encoding="utf-8").splitlines()
                _walk_label(self, h["content"], h["line_start"], h["line_end"], mlines)

            # expand_hops=1 pulls Project Helios public doc, NEVER secret doc
            out_hop = svc.tool_context({"question": q, "max_tokens": 4200, "expand_hops": 1}, principal=reader)
            hop_srcs = {h["source"] for h in out_hop["primary_hits"]}
            self.assertIn("sources/pub/helios_public.md", hop_srcs)
            self.assertNotIn("sources/secret/helios_secret.md", hop_srcs)
            self.assertNotIn("$99M", out_hop["context_markdown"])
        finally:
            svc.close()


if __name__ == "__main__":
    unittest.main()
