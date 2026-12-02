"""Regression tests for Track 2 P0: cross-process determinism, Track 2 windowing, and residual span packing."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.context import ContextPackEngine, build_query_plan
from wiki_context.mcp_server import KBService
from wiki_context.scaffold import init_vault
from wiki_context.sync import sync_vault


def _walk_label_strict(case: unittest.TestCase, content: str, a: int, b: int, file_lines: list[str]) -> None:
    shown = [ln.strip() for ln in content.strip().splitlines() if ln.strip()]
    case.assertTrue(shown)
    pos, last = a, None
    for ln in shown:
        while pos <= len(file_lines) and not file_lines[pos - 1].strip():
            pos += 1
        case.assertLessEqual(pos, len(file_lines))
        case.assertEqual(file_lines[pos - 1].strip(), ln)
        last = pos
        pos += 1
    case.assertLessEqual(last, b)


class Track2P0DeterminismAndWindowingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="wctx-p0-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_cross_process_pythonhashseed_determinism(self) -> None:
        vdir = self.root / "det_vault"
        init_vault(str(vdir), name="DetKB", layout="en", dry_run=False)
        for i in range(6):
            # Intentionally create tied BM25 scores and multi-word facets (`GPT-4`, `Alpha Beta`)
            (vdir / "sources" / f"doc-{i:02d}.md").write_text(
                f"# Note {i}\n\n"
                f"According to Alpha Beta report {i}, GPT-4 APIs showed instability in benchmark {i}.\n\n"
                + ("General context filler line without rare tokens.\n" * 12)
                + f"\nClosing remark {i} about institution data-driven policy.\n",
                encoding="utf-8",
            )
        sync_vault(str(vdir), rebuild=True)

        script = (
            "import json, sys\n"
            "from wiki_context.mcp_server import KBService\n"
            "svc = KBService(sys.argv[1])\n"
            "q = 'Does the Alpha Beta report describe GPT-4 APIs instability and data-driven institution policy?'\n"
            "cp = svc.tool_context({'question': q})\n"
            "sr = svc.tool_search({'query': q, 'k': 10})\n"
            "print(json.dumps({'md': cp['context_markdown'], 'phits': [(h['source'], h['line_start'], h['line_end'], h['score']) for h in cp['primary_hits']], 'shits': [(h['source'], h['line_start'], h['line_end'], h['score']) for h in sr['hits']]}, ensure_ascii=False))\n"
        )
        src_path = str(Path(__file__).resolve().parents[1] / "src")
        r0 = subprocess.check_output(
            [sys.executable, "-c", script, str(vdir)],
            env={**os.environ, "PYTHONHASHSEED": "0", "PYTHONPATH": src_path},
            text=True,
        )
        r42 = subprocess.check_output(
            [sys.executable, "-c", script, str(vdir)],
            env={**os.environ, "PYTHONHASHSEED": "42", "PYTHONPATH": src_path},
            text=True,
        )
        self.assertEqual(r0, r42)

    def test_bidirectional_window_expansion_prefers_preceding_match(self) -> None:
        vdir = self.root / "bidir_vault"
        init_vault(str(vdir), name="BidirKB", layout="en", dry_run=False)
        engine = ContextPackEngine(vdir)
        # High-value line sits immediately BEFORE the densest cluster, while trailing lines are pure filler.
        lines = [
            "Filler intro line 1 without keywords.",
            "Secondary clue: telemetry latency_budget_99ms applies here.",
            "Primary cluster: omega_protocol handshake completed safely.",
            "Primary cluster continuation: omega_protocol verified.",
            "Trailing filler A with zero query words at all.",
            "Trailing filler B with zero query words at all.",
            "Trailing filler C with zero query words at all.",
        ]
        text = "\n".join(lines)
        plan = build_query_plan("What is omega_protocol latency_budget_99ms handshake?")
        content, shown_s, shown_e, windowed = engine._window_block_safely(
            text,
            plan=plan,
            q_idf={"omega_protocol": 4.0, "latency_budget_99ms": 4.2, "handshake": 2.0},
            table_header="",
            max_chars=185,
            base_line_start=1,
        )
        self.assertTrue(windowed)
        self.assertIn("latency_budget_99ms", content)
        self.assertIn("omega_protocol", content)
        _walk_label_strict(self, content, shown_s, shown_e, lines)

    def test_long_single_line_sentence_aware_slicing(self) -> None:
        vdir = self.root / "longline_vault"
        init_vault(str(vdir), name="LongLineKB", layout="en", dry_run=False)
        engine = ContextPackEngine(vdir)
        # Construct a massive single-line paragraph where top single token appears early,
        # while the dense multi-token answer sentence sits much later in the paragraph.
        early_filler = " ".join(
            [f"Sentence {i}: The aurora initiative discussed routine budget items." for i in range(1, 20)]
        )
        late_answer = (
            "Crucially, prosecutor_brief_77k confirmed aurora initiative quantum_flux_99z penalty reached 42 million. "
        )
        tail_filler = " ".join([f"Outro {i}: minor administrative details followed." for i in range(1, 8)])
        long_line = f"{early_filler} {late_answer} {tail_filler}"
        plan = build_query_plan(
            "What did prosecutor_brief_77k confirm about aurora initiative quantum_flux_99z penalty?"
        )
        content, shown_s, shown_e, windowed = engine._window_block_safely(
            long_line,
            plan=plan,
            q_idf={
                "aurora": 1.2,
                "initiative": 1.0,
                "prosecutor_brief_77k": 5.0,
                "quantum_flux_99z": 5.0,
                "penalty": 3.0,
            },
            table_header="",
            max_chars=360,
            base_line_start=10,
        )
        self.assertTrue(windowed)
        self.assertEqual((shown_s, shown_e), (10, 10))
        self.assertIn("quantum_flux_99z", content)
        self.assertIn("prosecutor_brief_77k", content)

    def test_residual_disjoint_span_promotion_and_rollback_switch(self) -> None:
        vdir = self.root / "promo_vault"
        init_vault(str(vdir), name="PromoKB", layout="en", dry_run=False)
        filler = "\n".join(
            f"Filler paragraph {i}: routine procedural filings and court scheduling motions continued without new rulings."
            for i in range(1, 52)
        )
        doc_a = (
            "# Alpha Trial Investigation\n\n"
            "## 1\n\n"
            "AlphaTrial lead witness testified about AlphaTrial ledger irregularities in Manhattan.\n"
            "AlphaTrial examiners cited AlphaTrial Manhattan records and GammaPress summary findings.\n\n"
            + filler
            + "\n\nSeparately, ZetaVerdict_881m ruled that BetaAudit_55x restitution was mandatory.\n\n"
            + "\n".join(f"Closing filler {i}: administrative docket entries remained unchanged." for i in range(1, 10))
            + "\n"
        )
        (vdir / "sources" / "doc-a.md").write_text(doc_a, encoding="utf-8")
        for idx, (fname, title, body) in enumerate([
            ("doc-b.md", "Beta Overview", "BetaAudit_55x reviewed Manhattan restitution and GammaPress summary filings."),
            ("doc-c.md", "Gamma Press", "GammaPress summarized AlphaTrial Manhattan disclosures and BetaAudit_55x."),
            ("doc-d.md", "Delta Brief", "DeltaBrief covered AlphaTrial Manhattan hearings and restitution filings."),
            ("doc-e.md", "Epsilon Wire", "EpsilonWire tracked BetaAudit_55x restitution and GammaPress summary."),
            ("doc-f.md", "Theta Times", "ThetaTimes reported on Manhattan AlphaTrial compliance and BetaAudit_55x."),
            ("doc-g.md", "Sigma Journal", "SigmaJournal analyzed GammaPress, BetaAudit_55x, and Manhattan updates."),
        ], 1):
            uniq_pad = "\n".join(
                f"Unique dossier {idx} item {j}: distinct entity_ref_{idx}_{j} regulatory hearings continued."
                for j in range(1, 20)
            )
            (vdir / "sources" / fname).write_text(
                f"# {title}\n\n## 1\n\n{body}\n\n{uniq_pad}\n",
                encoding="utf-8",
            )
        sync_vault(str(vdir), rebuild=True)

        svc = KBService(vdir)
        try:
            q = (
                "Does the AlphaTrial report from Manhattan differ from the GammaPress summary, "
                "while also comparing what ZetaVerdict_881m ruled regarding BetaAudit_55x restitution?"
            )
            out_on = svc.tool_context({"question": q, "max_tokens": 3600})
            self.assertEqual(out_on["route"], "complex")
            phits = out_on["primary_hits"]
            m_path = svc.cfg.mirrors_root / "doc-a.md.md"
            if not m_path.is_file():
                m_path = svc.cfg.sources_root / "doc-a.md"
            flines = m_path.read_text(encoding="utf-8").splitlines()
            doc_a_hits = [h for h in phits if h["source"] == "sources/doc-a.md"]
            self.assertGreaterEqual(len(doc_a_hits), 1)
            for h in doc_a_hits:
                _walk_label_strict(self, h["content"], h["line_start"], h["line_end"], flines)
                for om in h.get("other_matches") or ():
                    self.assertTrue(om["end"] < h["line_start"] or om["start"] > h["line_end"])

            # Verify promoted residual span is strictly disjoint and complements base window
            promo_hits = [h for h in doc_a_hits if h.get("via_residual_span")]
            self.assertGreaterEqual(len(promo_hits), 1)
            base_h = [h for h in doc_a_hits if not h.get("via_residual_span")][0]
            pr = promo_hits[0]
            combined_a = base_h["content"] + "\n" + pr["content"]
            self.assertIn("ZetaVerdict_881m", combined_a)
            self.assertIn("AlphaTrial", combined_a)
            self.assertTrue(pr["line_end"] < base_h["line_start"] or pr["line_start"] > base_h["line_end"])
            for om in base_h.get("other_matches") or ():
                self.assertTrue(om["end"] < pr["line_start"] or om["start"] > pr["line_end"])

            # Verify rollback switch disables Track 2 promotion cleanly
            with mock.patch.dict(os.environ, {"WCTX_ENABLE_TRACK2_WINDOWING": "0"}):
                out_off = svc.tool_context({"question": q, "max_tokens": 3600})
                self.assertFalse(any(h.get("via_residual_span") for h in out_off["primary_hits"]))
        finally:
            svc.close()


if __name__ == "__main__":
    unittest.main()
