"""Regression tests for v0.5.14 production fixes:
1. TelemetryStore async writer blocks cleanly when idle (no 100Hz queue.get busy-poll).
2. VaultWatcherManager defaults to 5s poll (configurable via WCTX_WATCHER_POLL_SEC) and caches vault.json roots by mtime.
3. wiki_read tolerates start<=0 / end<=0 / reversed end<start / start>total_lines and supports mode='outline'.
4. Exact/high-overlap filename stem boost ranks the original contract above bid experience tables referencing its name (both SQLite & Memory), respecting ACL.
5. Meta-instruction terms (原文/行号/条款/关于) do not leak into missing_concepts, and all-DF=0 missing concepts skip redundant search_weighted probes.
"""

from __future__ import annotations

import os
import queue
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from wiki_context.context import PrefixACLPolicy, Principal, build_query_plan, compile_acl_filter
from wiki_context.mcp_server import KBService
from wiki_context.scaffold import init_vault
from wiki_context.search import BM25Index
from wiki_context.sync import sync_vault
from wiki_context.telemetry import TelemetryStore
from wiki_context.watcher import VaultWatcherManager


class _CountingQueue(queue.Queue):
    def __init__(self) -> None:
        super().__init__()
        self.get_calls = 0

    def get(self, block: bool = True, timeout: float | None = None):
        self.get_calls += 1
        return super().get(block=block, timeout=timeout)


class ProductionFixesV0514Test(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="wctx-v0514-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_telemetry_idle_no_spin_and_flush_works(self) -> None:
        db = self.root / "telemetry.sqlite"
        counting_q = _CountingQueue()
        with mock.patch("wiki_context.telemetry.queue.SimpleQueue", return_value=counting_q):
            store = TelemetryStore(db_path=db, async_writer=True, enabled=True)
        try:
            store.record({
                "vault_id": "v1",
                "mode": "stdio",
                "principal_uid": "u1",
                "tool": "wiki_context",
                "elapsed_ms": 12.0,
                "query": "hello",
            })
            store.flush(timeout=1.0)
            before_idle = counting_q.get_calls
            time.sleep(0.35)
            after_idle = counting_q.get_calls
            # Previously 0.35s / 0.01s = ~35 wakeups; now at most 1 (blocking call entered once)
            self.assertLessEqual(after_idle - before_idle, 1)

            listed = store.list_invocations(limit=10)
            self.assertEqual(len(listed["items"]), 1)
            self.assertEqual(listed["items"][0]["query"], "hello")
        finally:
            store.close()

    def test_watcher_caches_vault_config_by_mtime_and_respects_env(self) -> None:
        v = self.root / "vault"
        init_vault(v, layout="zh")
        with mock.patch.dict(os.environ, {"WCTX_WATCHER_POLL_SEC": "12"}):
            mgr_env = VaultWatcherManager(on_change=lambda _vid: None)
            self.assertEqual(mgr_env.poll_interval_sec, 12.0)

        mgr = VaultWatcherManager(on_change=lambda _vid: None)
        self.assertEqual(mgr.poll_interval_sec, 5.0)
        with mock.patch("wiki_context.watcher.VaultConfig.load", wraps=__import__("wiki_context.config", fromlist=["VaultConfig"]).VaultConfig.load) as spy:
            mgr.set_vaults({"main": v})
            self.assertEqual(spy.call_count, 1)
            # Calling _resolve_roots repeatedly while vault.json mtime is unchanged hits cache
            for _ in range(5):
                mgr._resolve_roots(v)
            self.assertEqual(spy.call_count, 1)
            # Touch vault.json to bump mtime_ns -> invalidates cache
            cfg_p = v / "vault.json"
            old_stat = cfg_p.stat()
            os.utime(cfg_p, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 5_000_000))
            mgr._resolve_roots(v)
            self.assertEqual(spy.call_count, 2)

    def test_wiki_read_tolerance_and_outline_mode_with_acl(self) -> None:
        v = self.root / "vault"
        init_vault(v, layout="zh")
        contract_lines = [
            "智慧园区弱电施工合同（测试版）",
            "签署日期：2026-01-10",
            "",
            "第一章 总则",
            "第一条 合同标的与范围",
            "甲方委托乙方承担智慧园区弱电工程。",
            "第二条 合同金额",
            "本合同含税总价为人民币 500 万元。",
            "",
            "第二章 违约责任",
            "第八条 违约条款",
            "若乙方逾期交付，每日按千分之二支付违约金。",
        ]
        (v / "史料" / "contract.md").write_text("\n".join(contract_lines) + "\n", encoding="utf-8")
        (v / "史料" / "secret").mkdir(parents=True, exist_ok=True)
        (v / "史料" / "secret" / "restricted.md").write_text("# Secret\nConfidential line.\n", encoding="utf-8")
        (v / "知识库" / "summary.md").write_text(
            "# 合同综述\n\n## 概览\n\n合同要点汇总。\n\n## 来源\n\n- 史料/contract.md\n",
            encoding="utf-8",
        )
        sync_vault(v)

        acl_rules = {"guest": {"allow": ["史料/contract.md"]}}
        guest = Principal(uid="guest", groups=("guest",))
        svc = KBService(v, policy=PrefixACLPolicy(acl_rules, allow_when_unconfigured=False))
        try:
            # 1. Range tolerance: start=0, reversed start>end, negative end, start > total_lines
            r0 = svc.tool_read({"source": "史料/contract.md", "start": 0, "end": 3}, principal=guest)
            self.assertNotIn("error", r0)
            self.assertEqual(r0["start"], 1)
            self.assertEqual(r0["end"], 3)
            self.assertIn("range_adjusted", r0)

            r_rev = svc.tool_read({"source": "史料/contract.md", "start": 14, "end": 4}, principal=guest)
            self.assertNotIn("error", r_rev)
            self.assertEqual(r_rev["start"], 4)
            self.assertEqual(r_rev["end"], 14)
            self.assertIn("swapped reversed range", r_rev["range_adjusted"])
            self.assertIn("第一章 总则", r_rev["text"])

            r_neg_end = svc.tool_read({"source": "史料/contract.md", "start": 4, "end": -2}, principal=guest)
            self.assertNotIn("error", r_neg_end)
            self.assertEqual(r_neg_end["start"], 4)
            self.assertIn("range_adjusted", r_neg_end)

            r_eof = svc.tool_read({"source": "史料/contract.md", "start": 999, "end": 1020}, principal=guest)
            self.assertNotIn("error", r_eof)
            self.assertEqual(r_eof["text"], "")
            self.assertIn("exceeds total_lines", r_eof["note"])

            # 2. mode="outline" on primary source (Chinese contract headings scanned cleanly)
            out_src = svc.tool_read({"source": "史料/contract.md", "mode": "outline"}, principal=guest)
            self.assertNotIn("error", out_src)
            self.assertEqual(out_src["mode"], "outline")
            self.assertGreater(out_src["total_lines"], len(contract_lines))
            headings = [s["heading"] for s in out_src["sections"]]
            self.assertIn("第一章 总则", headings)
            self.assertIn("第八条 违约条款", headings)
            sec8 = next(s for s in out_src["sections"] if s["heading"] == "第八条 违约条款")
            self.assertIn(f"L{sec8['line_start']}-L{sec8['line_end']} | 第八条 违约条款", out_src["text"])

            # 3. mode="outline" on compiled Wiki page & catalog
            out_wiki = svc.tool_read({"source": "知识库/summary.md", "mode": "outline"}, principal=guest)
            self.assertEqual(out_wiki["mode"], "outline")
            self.assertTrue(any(s["heading"] == "概览" for s in out_wiki["sections"]))

            out_cat = svc.tool_read({"source": "目录.md", "mode": "outline"}, principal=guest)
            self.assertEqual(out_cat["mode"], "outline")

            # 4. ACL enforcement on mode="outline"
            denied = svc.tool_read({"source": "史料/secret/restricted.md", "mode": "outline"}, principal=guest)
            self.assertIn("Access denied", denied.get("error", ""))
        finally:
            svc.close()

    def test_filename_stem_boost_beats_referencing_experience_table_sqlite_and_memory(self) -> None:
        v = self.root / "vault"
        init_vault(v, layout="zh")
        target_name = "中铁建智慧园区弱电施工总包合同2024"
        (v / "史料" / f"{target_name}.md").write_text(
            "# 第一条 总则\n本文件规定了甲方与乙方在园区监控、门禁、综合布线及售后维保方面的权利义务。\n",
            encoding="utf-8",
        )
        # Experience table repeats the exact contract name multiple times in body text!
        (v / "史料" / "标书业绩汇总表.md").write_text(
            f"# 历史业绩表\n| 序号 | 业绩名称 |\n|---|---|\n"
            f"| 1 | {target_name} |\n"
            f"| 2 | {target_name}（二期补充协议） |\n"
            f"| 3 | {target_name}（竣工验收单） |\n",
            encoding="utf-8",
        )
        sync_vault(v)

        restricted_policy = PrefixACLPolicy(
            {"guest": {"allow": ["史料/标书业绩汇总表.md"]}},
            allow_when_unconfigured=False,
        )
        restricted_acl = compile_acl_filter(restricted_policy, Principal(uid="guest", groups=("guest",)))

        for backend in ("sqlite", "memory"):
            idx = BM25Index(v, backend=backend)
            try:
                hits = idx.search(f"{target_name}.pdf", k=5)
                self.assertTrue(hits, f"expected hits for backend={backend}")
                self.assertEqual(
                    hits[0]["source"],
                    f"史料/{target_name}.md",
                    f"contract should outrank referencing table on backend={backend}, got {hits[0]['source']}",
                )
                acl_hits = idx.search(f"{target_name}.pdf", k=5, acl_filter=restricted_acl)
                self.assertTrue(
                    all(h["source"] != f"史料/{target_name}.md" for h in acl_hits),
                    f"ACL-denied contract leaked on backend={backend}",
                )
            finally:
                idx.close()

    def test_meta_instruction_filter_and_df_zero_probe_short_circuit(self) -> None:
        q = "请给出关于智慧园区合同违约责任条款的原文和行号"
        plan = build_query_plan(q)
        concept_labels = {lbl for lbl, _ in plan.core_concepts}
        for noise in ("原文", "行号", "条款", "关于"):
            self.assertNotIn(noise, concept_labels)

        v = self.root / "vault"
        init_vault(v, layout="zh")
        (v / "史料" / "contract.md").write_text(
            "# 违约条款\n智慧园区合同规定：若延迟交付超过十日，需支付违约金。\n",
            encoding="utf-8",
        )
        sync_vault(v)

        svc = KBService(v)
        try:
            snap = svc._get_snapshot()
            with mock.patch.object(snap.index, "search_weighted", wraps=snap.index.search_weighted) as spy_search:
                res = svc.context_engine.build(
                    snap,
                    "请给出关于智慧园区合同违约条款以及量子纠缠补偿机制的原文和行号",
                )
                # Main call is [0]; pre_missing probe for df==0 concept ("量子...") must be skipped in secondary calls
                secondary_queries = [str(c.kwargs.get("query_text", "")) for c in spy_search.call_args_list[1:]]
                # At most 1 facet probe if facets >= 2, never a duplicate pre_missing probe; and if single-facet, 0 calls
                quantum_calls = [qtxt for qtxt in secondary_queries if "量子" in qtxt]
                self.assertLessEqual(len(quantum_calls), 1)
                self.assertIn("违约条款", res["context_markdown"])
                self.assertNotIn("原文", res["missing_concepts"])
                self.assertNotIn("行号", res["missing_concepts"])
                self.assertNotIn("条款", res["missing_concepts"])
                self.assertNotIn("关于", res["missing_concepts"])
                self.assertTrue(any("量子" in m for m in res["missing_concepts"]))
        finally:
            svc.close()


if __name__ == "__main__":
    unittest.main()
