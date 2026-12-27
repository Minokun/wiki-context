"""Tests for v0.8.19 dual-layer Wiki+L2 retrieval & Chinese missing_concepts guardrails."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.context import (
    ContextPackEngine,
    PrefixACLPolicy,
    Principal,
    _extract_wiki_rm3_terms,
    _is_pinpoint_fact_query,
    build_query_plan,
)
from wiki_context.freshness import snapshot_wiki_hashes
from wiki_context.indexer import rebuild_index
from wiki_context.mcp_server import KBService
from wiki_context.scaffold import init_vault
from wiki_context.sync import sync_vault


class DualLayerRetrievalV0819Test(unittest.TestCase):
    def _build_vault(self, root: Path) -> Path:
        v = root / "vault"
        init_vault(v, name="DualLayerTest", layout="zh")
        src = v / "史料"
        wiki = v / "知识库"

        # Formal primary docs
        (src / "安全管理").mkdir(parents=True, exist_ok=True)
        (src / "通用标准").mkdir(parents=True, exist_ok=True)
        (src / "机密").mkdir(parents=True, exist_ok=True)
        (src / "长尾").mkdir(parents=True, exist_ok=True)

        (src / "安全管理" / "高处作业与防坠落管理规定.md").write_text(
            "# 高处作业与防坠落管理规定\n\n"
            "## 1. 气象停工阈值\n"
            "阵风风速达到 10.8 m/s（6 级）及以上或出现雷电预警、暴雨能见度低于 50 m 时，立即终止一切室外登高作业。\n",
            encoding="utf-8",
        )
        (src / "通用标准" / "TB_T_2075_零部件.md").write_text(
            "# TB/T 2075 接触网零部件技术条件\n\n"
            "## 1. 紧固力矩\n"
            "| 零部件代号 | 螺栓规格 | 标准拧紧力矩 | 允许误差 |\n"
            "| --- | --- | --- | --- |\n"
            "| TBT-CL-16 | M16 10.9级 | 215 N·m | ±12 N·m |\n",
            encoding="utf-8",
        )
        (src / "通用标准" / "GB_50157_供电.md").write_text(
            "# GB 50157 地铁设计规范\n\n"
            "## 1. 牵引网电压\n"
            "直流 1500 V 牵引网正常波动范围为 1000 V 至 1800 V，瞬态峰值不超过 1950 V。\n",
            encoding="utf-8",
        )
        (src / "机密" / "秘密薪酬计划.md").write_text(
            "# 秘密薪酬计划\n\n"
            "## 1. 核心奖金池\n"
            "绝密年度绩效奖金系数设为 ALPHA-SECRET-99，仅供管理员查阅。\n",
            encoding="utf-8",
        )
        (src / "长尾" / "隧道渗漏水堵漏工艺.md").write_text(
            "# 隧道渗漏水堵漏工艺\n\n"
            "## 1. 环氧注浆\n"
            "每隔 250 mm 钻设注浆孔，采用低压 0.35 MPa 聚氨酯浆液逐孔压注。\n",
            encoding="utf-8",
        )
        # Filler docs to create realistic primary-vs-wiki n_sources gap
        (src / "日常").mkdir(parents=True, exist_ok=True)
        for i in range(1, 25):
            (src / "日常" / f"巡检日志_{i:02d}.md").write_text(
                f"# 巡检日志 {i:02d}\n\n## 概况\n常规巡检第 {i} 期无异常，接触网状态正常。\n",
                encoding="utf-8",
            )

        # Compiled Wiki pages
        (wiki / "大风大雨天能不能爬高干活.md").write_text(
            "---\n"
            "title: 大风大雨天能不能爬高干活\n"
            "type: source\n"
            "status: reviewed\n"
            "sources:\n"
            "  - 史料/安全管理/高处作业与防坠落管理规定.md\n"
            "---\n\n"
            "# 大风大雨天能不能爬高干活\n\n"
            "## 概览\n"
            "刮大风、打雷或下大雨看不清时必须立即终止一切室外登高作业，阵风风速超标需停工下撤。\n\n"
            "## 来源\n- 史料/安全管理/高处作业与防坠落管理规定.md\n",
            encoding="utf-8",
        )
        (wiki / "接触网零部件与力矩概览.md").write_text(
            "---\n"
            "title: 接触网零部件与力矩概览\n"
            "type: source\n"
            "status: reviewed\n"
            "sources:\n"
            "  - 史料/通用标准/TB_T_2075_零部件.md\n"
            "---\n\n"
            "# 接触网零部件与力矩概览\n\n"
            "## 概览\n"
            "TB/T 2075 规范了 M16 螺栓 TBT-CL-16 标准拧紧力矩与允许误差要求。\n\n"
            "## 来源\n- 史料/通用标准/TB_T_2075_零部件.md\n",
            encoding="utf-8",
        )
        (wiki / "机密奖金汇总.md").write_text(
            "---\n"
            "title: 机密奖金汇总\n"
            "type: source\n"
            "status: reviewed\n"
            "sources:\n"
            "  - 史料/机密/秘密薪酬计划.md\n"
            "---\n\n"
            "# 机密奖金汇总\n\n"
            "## 概览\n"
            "年终激励发放办法与 ALPHA-SECRET-99 核心奖金系数说明。\n\n"
            "## 来源\n- 史料/机密/秘密薪酬计划.md\n",
            encoding="utf-8",
        )

        sync_vault(v, rebuild=False)
        snapshot_wiki_hashes(v)
        rebuild_index(v, force=True)
        return v

    def test_pinpoint_query_suppresses_wiki_while_overview_retains_wiki(self) -> None:
        self.assertTrue(_is_pinpoint_fact_query("TB/T 2075 中 TBT-CL-16 M16 螺栓标准拧紧力矩"))
        self.assertTrue(_is_pinpoint_fact_query("GB 50157 第 15.6.8 条电压阈值"))
        self.assertFalse(_is_pinpoint_fact_query("刮大风打雷下雨的时候还能不能爬高干活"))
        self.assertFalse(_is_pinpoint_fact_query("接触网6C系统是哪个系统的简称？"))

        with tempfile.TemporaryDirectory() as td:
            v = self._build_vault(Path(td))
            svc = KBService(v)
            try:
                # Pinpoint standard/code/torque query: Wiki suppressed, exact raw table returned
                res_pf = svc.tool_context({"question": "TB/T 2075 中 TBT-CL-16 M16 螺栓标准拧紧力矩"})
                self.assertEqual(res_pf["wiki_hits"], [])
                self.assertEqual(res_pf["primary_hits"][0]["source"], "史料/通用标准/TB_T_2075_零部件.md")
                self.assertIn("215 N·m", res_pf["primary_hits"][0]["content"])

                # Conceptual/overview query: Wiki retained
                res_ov = svc.tool_context({"question": "刮大风打雷下雨的时候还能不能爬高干活"})
                self.assertGreaterEqual(len(res_ov["wiki_hits"]), 1)
                self.assertEqual(res_ov["wiki_hits"][0]["source"], "知识库/大风大雨天能不能爬高干活.md")
                self.assertIn(
                    "史料/安全管理/高处作业与防坠落管理规定.md",
                    {h["source"] for h in res_ov["primary_hits"]},
                )
                self.assertIn("10.8 m/s", res_ov["context_markdown"])
            finally:
                svc.close()

    def test_scale_invariant_wiki_gate_keeps_confident_and_prunes_weak_tail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = self._build_vault(Path(td))
            svc = KBService(v)
            try:
                # Even if L2 score is vastly higher (simulated heterogeneous IDF ratio),
                # a confident Wiki hit (>= 5.5 and >= 2 matched tokens) must survive!
                snap = svc._get_snapshot()
                orig_search_w = snap.index.search_weighted

                def _inflated_l2(q_counts, groups, **kwargs):
                    hits = orig_search_w(q_counts, groups, **kwargs)
                    return [{**h, "score": max(80.0, float(h.get("score") or 0.0) * 10.0)} for h in hits]

                with mock.patch.object(snap.index, "search_weighted", side_effect=_inflated_l2):
                    res = svc.tool_context({"question": "刮大风打雷下雨的时候还能不能爬高干活"})
                self.assertIn(
                    "知识库/大风大雨天能不能爬高干活.md",
                    {w["source"] for w in res["wiki_hits"]},
                )

                # Uncompiled tail query with unrelated docs should not pull weak irrelevant Wiki noise
                res_tail = svc.tool_context({"question": "隧道渗漏水钻孔灌注环氧聚氨酯浆液压力"})
                self.assertEqual(res_tail["primary_hits"][0]["source"], "史料/长尾/隧道渗漏水堵漏工艺.md")
                self.assertEqual(res_tail["wiki_hits"], [])
            finally:
                svc.close()

    def test_acl_safe_wiki_rm3_never_leaks_denied_wiki_or_global_df(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = self._build_vault(Path(td))
            acl = PrefixACLPolicy({"reader": {"allow": ["史料/安全管理/**", "史料/通用标准/**"], "deny": ["史料/机密/**"]}})
            svc = KBService(v, policy=acl)
            try:
                reader = Principal(uid="u1", groups=("reader",))
                # Restricted reader querying denied Wiki topic must get zero secret Wiki/primary/RM3 leak
                res_sec = svc.tool_context({"question": "年终激励核心奖金系数"}, principal=reader)
                self.assertEqual(res_sec["wiki_hits"], [])
                self.assertNotIn("史料/机密/秘密薪酬计划.md", {h["source"] for h in res_sec["primary_hits"]})
                self.assertNotIn("ALPHA-SECRET-99", res_sec["context_markdown"])

                # Restricted reader must NOT invoke global tokens_df inside _extract_wiki_rm3_terms
                snap = svc._get_snapshot()
                with mock.patch.object(snap.index, "tokens_df", side_effect=AssertionError("global DF leak!")):
                    terms = _extract_wiki_rm3_terms(
                        [{"score": 12.0, "title": "高处作业", "heading": "气象停工", "text": "阵风风速 10.8 终止登高"}],
                        snap.index,
                        allow_vocab_lookup=False,
                    )
                    self.assertTrue(terms)

                    res_ok = svc.tool_context({"question": "刮大风打雷下雨的时候还能不能爬高干活"}, principal=reader)
                    self.assertIn(
                        "史料/安全管理/高处作业与防坠落管理规定.md",
                        {h["source"] for h in res_ok["primary_hits"]},
                    )
            finally:
                svc.close()

    def test_chinese_missing_concepts_cleans_fragments_and_preserves_real_gaps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = self._build_vault(Path(td))
            svc = KBService(v)
            try:
                snap = svc._get_snapshot()
                eng = svc.context_engine

                # 1. Spacing normalization: "1500V" matches "1500 V"
                p_volt = build_query_plan("GB 50157 1500V 波动范围")
                ta_v, _ = eng._classify_missing_concepts(
                    p_volt,
                    "gb 50157 直流 1500 v 牵引网正常波动范围 1000 v 至 1800 v",
                    index=snap.index,
                    vault_gap_only_en=True,
                    top_l2_score=20.0,
                    allow_vocab_lookup=True,
                )
                self.assertNotIn("1500V", ta_v)

                # 2. Colloquial CJK fragments suppressed on answerable queries
                res_ans = svc.tool_context({"question": "刮大风、打雷或下大雨的时候还能不能爬高干活"})
                self.assertEqual(res_ans["missing_concepts"], [])

                # 3. Real absent Chinese entities (including >8-char unpunctuated runs) & tech/standard codes MUST remain Tier A
                for q_null, expected in (
                    ("量子弓网检测原理", "量子弓网"),
                    ("包银高铁接触网招标", "包银高铁"),
                    ("火星轨道供电方案", "火星轨道"),
                    ("火星轨道无线受流实验报告在哪", "火星轨道"),
                    ("氢燃料电池电堆双极板腐蚀测试方法", "氢燃料电池"),
                    ("TB/T 9999 螺栓要求", "TB/T 9999"),
                    ("LZR-99 故障码含义", "LZR-99"),
                ):
                    plan_n = build_query_plan(q_null)
                    ta_n, _ = eng._classify_missing_concepts(
                        plan_n,
                        "接触网常规巡检与标准说明",
                        index=snap.index,
                        vault_gap_only_en=True,
                        top_l2_score=18.0,
                        allow_vocab_lookup=True,
                    )
                    self.assertTrue(
                        any(expected in item for item in ta_n),
                        f"Expected '{expected}' in missing_concepts for '{q_null}', got {ta_n}",
                    )

                # 3b. Negated, truncated, or legitimate domain terms MUST NOT be silenced as covered/fragments
                for q_adv, doc_txt, expected in (
                    ("光伏不发电", "光伏阵列正常发电", "光伏不发电"),
                    ("火星轨道无线测试", "火星轨道无线", "火星轨道无线测试"),
                    ("量子通信卫星系统", "量子力学 通信协议 传统系统架构", "量子通信卫星"),
                    ("拉萨地铁刚性接触网", "拉萨地区没有地铁 只有普通接触网", "刚性接触网"),
                    ("用户手册", "常规说明", "用户手册"),
                    ("用电安全", "常规说明", "用电安全"),
                    ("董事会纪要", "常规说明", "董事会"),
                    ("器件损坏", "常规说明", "损坏"),
                ):
                    plan_a = build_query_plan(q_adv)
                    ta_a, _ = eng._classify_missing_concepts(
                        plan_a,
                        doc_txt,
                        index=snap.index,
                        vault_gap_only_en=False,
                        top_l2_score=0.0,
                        allow_vocab_lookup=False,
                    )
                    self.assertTrue(
                        any(expected in item for item in ta_a),
                        f"Expected '{expected}' in missing_concepts for '{q_adv}' vs '{doc_txt}', got {ta_a}",
                    )

                # 4. Restricted ACL caller must NOT query tokens_df in _classify_missing_concepts
                with mock.patch.object(snap.index, "tokens_df", side_effect=AssertionError("global DF leak!")):
                    plan_r = build_query_plan("量子弓网检测原理")
                    ta_r, _ = eng._classify_missing_concepts(
                        plan_r,
                        "常规说明",
                        index=snap.index,
                        vault_gap_only_en=True,
                        top_l2_score=18.0,
                        allow_vocab_lookup=False,
                    )
                    self.assertIn("量子弓网", ta_r)
            finally:
                svc.close()

    def test_wiki_project_conflict_and_low_relevance_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = self._build_vault(Path(td))
            src = v / "史料" / "项目"
            wiki = v / "知识库"
            src.mkdir(parents=True, exist_ok=True)
            (src / "成都地铁27号线_方案.md").write_text(
                "# 成都地铁27号线供电与检测方案\n\n成都地铁27号线导高设计值为 4050 mm。\n",
                encoding="utf-8",
            )
            (src / "郑州地铁8号线_交底.md").write_text(
                "# 郑州地铁8号线施工交底\n\n郑州地铁8号线正线导高设计值为 4200 mm，热滑限速 60 km/h。\n",
                encoding="utf-8",
            )
            (wiki / "成都地铁27号线供电与检测方案.md").write_text(
                "---\ntitle: 成都地铁27号线供电与检测方案\ntype: source\nstatus: reviewed\n"
                "sources:\n  - 史料/项目/成都地铁27号线_方案.md\n---\n\n"
                "# 成都地铁27号线供电与检测方案\n\n## 概览\n成都地铁27号线导高设计值、热滑限速与验收要点。\n",
                encoding="utf-8",
            )
            snapshot_wiki_hashes(v)
            sync_vault(v)
            rebuild_index(v)

            svc = KBService(v)
            try:
                res_zz = svc.tool_context({"question": "郑州地铁8号线导高设计值和热滑限速"})
                self.assertTrue(any("郑州地铁8号线" in h["source"] for h in res_zz["primary_hits"]))
                self.assertFalse(
                    any("成都地铁27号线" in w["source"] for w in res_zz["wiki_hits"]),
                    f"Wrong-city Wiki leaked: {[w['source'] for w in res_zz['wiki_hits']]}",
                )

                res_cd = svc.tool_context({"question": "成都地铁27号线导高设计值与验收要点"})
                self.assertTrue(
                    any("成都地铁27号线" in w["source"] for w in res_cd["wiki_hits"]),
                    f"Matching-city Wiki dropped: {[w['source'] for w in res_cd['wiki_hits']]}",
                )
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()
