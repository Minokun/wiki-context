"""Unit tests for P1: standard-code normalization, SQLite derived structural edges, ACL pre-filtering, and legacy index fallback."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.context import PrefixACLPolicy, Principal  # noqa: E402
from wiki_context.edges import (  # noqa: E402
    extract_canonical_std_variants,
    extract_doc_links,
    extract_doc_targets,
    normalize_std_code,
)
from wiki_context.mcp_server import KBService  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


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


class P1StructuralEdgesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="wctx-p1-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_standard_normalization_and_boundary_preservation(self) -> None:
        self.assertEqual(normalize_std_code("TBT", "2075.1 - 2020"), "TB/T 2075.1-2020")
        self.assertEqual(normalize_std_code("GBT", "32575-2023"), "GB/T 32575-2023")
        self.assertEqual(normalize_std_code("IEC", "60870-5-104"), "IEC 60870-5-104")
        self.assertEqual(normalize_std_code("ISO", "8601"), "ISO 8601")
        self.assertEqual(normalize_std_code("RFC", "2020"), "RFC 2020")

        variants = extract_canonical_std_variants(
            "Check TBT-2075.1-2020, GBT32575-2023, IEC 60870-5-104, ISO 8601, and RFC 2020."
        )
        cans = {can for _, can in variants}
        self.assertIn("TB/T 2075.1-2020", cans)
        self.assertIn("GB/T 32575-2023", cans)
        self.assertIn("IEC 60870-5-104", cans)
        self.assertIn("ISO 8601", cans)
        self.assertIn("RFC 2020", cans)

        # Lowercase English prose like "in 2020" or "en 100" must NOT trigger false 2-letter std codes
        self.assertEqual(extract_canonical_std_variants("Published en 2020 and tb 100"), [])

    def test_edge_extraction_and_path_traversal_rejection(self) -> None:
        txt = (
            "# SOP Winter Check\n\n"
            "See [[appendix-a|Appendix A]] and [Spec B](../specs/spec-b.md#L10) and ![img](../img/x.png).\n"
            "Also follow TBT-2075.1-2020 and RFC 9110, but ignore [Esc](../../../../etc/passwd.md) and [Web](https://example.com/a.md).\n"
        )
        links = extract_doc_links("史料/ops/sop.md", txt, "史料/")
        edge_set = {(tk, et) for _, tk, et in links}
        self.assertIn(("appendix-a", "wikilink"), edge_set)
        self.assertIn(("specs/spec-b.md", "md_link"), edge_set)
        self.assertIn(("tb/t 2075.1-2020", "std_citation"), edge_set)
        self.assertIn(("rfc 9110", "std_citation"), edge_set)
        self.assertFalse(any("passwd" in tk or "example.com" in tk or ".png" in tk for tk, _ in edge_set))

        targets = extract_doc_targets(
            "史料/standards/tb2075.md",
            "# TB/T 2075.1-2020 腕臂标准\n\n标准编号：TB/T 2075.1-2020\n",
            "史料/",
        )
        tset = {(tk, kd) for tk, kd, _ in targets}
        self.assertIn(("tb2075", "wikilink_stem"), tset)
        self.assertIn(("standards/tb2075.md", "path"), tset)
        self.assertIn(("tb/t 2075.1-2020", "std_id"), tset)

    def test_end_to_end_1hop_edge_acl_ambiguity_and_rollback(self) -> None:
        vdir = self.root / "edge_vault"
        init_vault(str(vdir), name="EdgeKB", layout="zh", dry_run=False)
        src = vdir / "史料"
        files = {
            "ops/sop-frost.md": (
                "# 低温覆冰夜间告警处置\n\n"
                "触发代号 FROST-71 告警完成除冰后，具体补偿系数见 [[appendix-b-calib]]。\n"
            ),
            "appendices/appendix-b-calib.md": (
                "# 激光测距低温校准附表\n\n"
                "## 参数限值\n\n"
                "温度补偿系数为 +0.18 mm/℃，静态允许最大偏差 ±8 mm。\n"
            ),
            "ops/acl-caller.md": (
                "# 公开月报\n\n"
                "代号 ACL-AUDIT-99 月报引用加密附件 [机密阈值](../机密/secret-vals.md)。\n"
            ),
            "机密/secret-vals.md": (
                "# 机密阈值清单\n\n"
                "核心加密密钥口令为 SECRET-TOKEN-XYZ-777。\n"
            ),
            "ops/ambig-caller.md": (
                "# 歧义调用记录\n\n"
                "代号 AMBIG-88 流程引用了未限定目录的 [[验收规范]]。\n"
            ),
            "dept-a/验收规范.md": "# 部门A《验收规范》\n\n合格率 99.1%。\n",
            "dept-b/验收规范.md": "# 部门B《验收规范》\n\n延时上限 30 ms。\n",
            "standards/rfc9110.md": (
                "# RFC 9110 HTTP Semantics\n\n"
                "Standard ID: RFC 9110.\n\n"
                "503 responses SHOULD carry `Retry-After`.\n"
            ),
            "ops/note-backoff.md": (
                "# 网关过载退避记录\n\n"
                "出现 BACKOFF-503 限流熔断时遵循 RFC 9110。\n"
            ),
        }
        for rel, content in files.items():
            p = src / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        sync_vault(str(vdir), rebuild=True)

        policy = PrefixACLPolicy(
            group_rules={
                "guest": {"allow": ["史料/"], "deny": ["史料/机密/"]},
                "admin": {"allow": ["史料/"]},
            }
        )
        guest = Principal(uid="guest", groups=("guest",))
        admin = Principal(uid="admin", groups=("admin",))
        svc = KBService(vdir, policy=policy)
        try:
            # 1) Implicit 1-hop [[wikilink]] + standard citation with zero target-word overlap in query
            out1 = svc.tool_context({"question": "FROST-71 夜间除冰完成后具体要求是什么？"}, principal=guest)
            srcs1 = [h["source"] for h in out1["primary_hits"]]
            self.assertIn("史料/ops/sop-frost.md", srcs1)
            self.assertIn("史料/appendices/appendix-b-calib.md", srcs1)
            self.assertIn("+0.18", out1["context_markdown"])
            edge_blk = [h for h in out1["primary_hits"] if h["source"] == "史料/appendices/appendix-b-calib.md"][0]
            self.assertEqual(edge_blk["via_edge"], "wikilink")
            mlines = (svc.cfg.mirrors_root / "appendices/appendix-b-calib.md.md").read_text(encoding="utf-8").splitlines()
            _walk_label_strict(self, edge_blk["content"], edge_blk["line_start"], edge_blk["line_end"], mlines)

            out_std = svc.tool_context({"question": "遇到 BACKOFF-503 限流熔断时应使用什么头部？"}, principal=guest)
            self.assertIn("史料/standards/rfc9110.md", [h["source"] for h in out_std["primary_hits"]])
            self.assertIn("Retry-After", out_std["context_markdown"])

            # 2) ACL boundary: guest MUST NOT get secret doc via outgoing edge, admin CAN
            out_acl_g = svc.tool_context({"question": "ACL-AUDIT-99 月报引用的阈值口令是什么？"}, principal=guest)
            self.assertNotIn("史料/机密/secret-vals.md", [h["source"] for h in out_acl_g["primary_hits"]])
            self.assertNotIn("SECRET-TOKEN-XYZ-777", out_acl_g["context_markdown"])

            out_acl_a = svc.tool_context({"question": "ACL-AUDIT-99 月报引用的阈值口令是什么？"}, principal=admin)
            self.assertIn("史料/机密/secret-vals.md", [h["source"] for h in out_acl_a["primary_hits"]])
            self.assertIn("SECRET-TOKEN-XYZ-777", out_acl_a["context_markdown"])

            # 3) Non-singleton ambiguity suppression: [[验收规范]] maps to 2 files -> no via_edge expansion to either
            out_amb = svc.tool_context({"question": "AMBIG-88 流程引用的歧义目标是什么？"}, principal=guest)
            self.assertFalse(any(h.get("via_edge") and "验收规范" in h["source"] for h in out_amb["primary_hits"]))

            # 4) Rollback switch disables edge expansion cleanly
            with mock.patch.dict(os.environ, {"WCTX_ENABLE_P1_STRUCTURAL_EDGES": "0"}):
                out_off = svc.tool_context({"question": "FROST-71 夜间除冰完成后具体要求是什么？"}, principal=guest)
                self.assertFalse(any(h.get("via_edge") for h in out_off["primary_hits"]))
        finally:
            svc.close()

    def test_legacy_index_without_edge_tables_loads_cleanly(self) -> None:
        vdir = self.root / "legacy_vault"
        init_vault(str(vdir), name="LegacyKB", layout="zh", dry_run=False)
        (vdir / "史料" / "a.md").write_text("# Doc A\n\nFollow [[b]].\n", encoding="utf-8")
        (vdir / "史料" / "b.md").write_text("# Doc B\n\nTarget value 42.\n", encoding="utf-8")
        sync_vault(str(vdir), rebuild=True)

        # Simulate pre-P1 bm25.sqlite by dropping the 3 derived edge tables
        cur_meta = json.loads((vdir / "史料_md" / ".index" / "current.json").read_text(encoding="utf-8"))
        db_path = vdir / "史料_md" / ".index" / cur_meta["generation_id"] / "bm25.sqlite"
        with contextlib.closing(sqlite3.connect(str(db_path))) as con:
            con.executescript(
                "DROP TABLE IF EXISTS doc_targets; DROP TABLE IF EXISTS doc_links; DROP TABLE IF EXISTS doc_link_candidates;"
            )
            con.commit()

        svc = KBService(vdir)
        try:
            snap = svc._get_snapshot()
            self.assertFalse(snap.index._has_doc_edges)
            out = svc.tool_context({"question": "Doc A 说了什么？"})
            self.assertGreaterEqual(len(out["primary_hits"]), 1)
            self.assertFalse(any(h.get("via_edge") for h in out["primary_hits"]))
        finally:
            svc.close()


if __name__ == "__main__":
    unittest.main()
