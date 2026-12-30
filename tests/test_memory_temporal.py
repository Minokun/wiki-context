"""Unit tests for PR-2 (D1): bilingual ZH/EN temporal parsing & bi-temporal recall."""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import statistics
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from wiki_context.cli import main as cli_main
from wiki_context.memory import MemoryEngine, MemoryNote, MemoryStore
from wiki_context.memory_broker import MemoryBroker
from wiki_context.memory_mcp import GlobalMemoryService
from wiki_context.memory_temporal import (
    coerce_occurred_iso,
    extract_query_temporal_span,
    merge_occurred_spans,
    note_event_span,
    parse_temporal_bound,
)
from wiki_context.scaffold import init_vault
from wiki_context.time_utils import SHANGHAI_TZ

FIXED_NOW = dt.datetime(2026, 12, 29, 10, 0, 0, tzinfo=SHANGHAI_TZ)


class TestMemoryTemporalParser(unittest.TestCase):
    def test_golden_and_trap_matrix_over_80_cases(self) -> None:
        # (query, expected_start_prefix_or_None, expected_end_prefix_or_None)
        positives: list[tuple[str, str, str]] = [
            # Compound relative-year + quarter
            ("去年Q2故障", "2025-04-01", "2025-06-30"),
            ("去年 Q1 的发布问题", "2025-01-01", "2025-03-31"),
            ("去年第二季度预算", "2025-04-01", "2025-06-30"),
            ("今年三季度指标", "2026-07-01", "2026-09-30"),
            ("今年第4季度上线计划", "2026-10-01", "2026-12-31"),
            ("前年Q4回顾", "2024-10-01", "2024-12-31"),
            ("last year Q2 outage", "2025-04-01", "2025-06-30"),
            ("last year's Q3 report", "2025-07-01", "2025-09-30"),
            ("this year Q1 goals", "2026-01-01", "2026-03-31"),
            ("this year Q4 review", "2026-10-01", "2026-12-31"),
            # Explicit full calendar dates
            ("2026-06-01 的部署记录", "2026-06-01", "2026-06-01"),
            ("2025/11/15 migration notes", "2025-11-15", "2025-11-15"),
            ("2026年12月25日修改的配置", "2026-12-25", "2026-12-25"),
            ("2026年3月5号会议纪要", "2026-03-05", "2026-03-05"),
            ("2024-02-29 闰日故障", "2024-02-29", "2024-02-29"),
            # Explicit year+quarter
            ("2025Q1 架构评审", "2025-01-01", "2025-03-31"),
            ("2025-Q3 roadmap", "2025-07-01", "2025-09-30"),
            ("2026 Q2 summary", "2026-04-01", "2026-06-30"),
            ("Q4 2025 retro", "2025-10-01", "2025-12-31"),
            ("2025年第二季度总结", "2025-04-01", "2025-06-30"),
            ("2026年第1季度OKR", "2026-01-01", "2026-03-31"),
            # Explicit year+month
            ("2026-11 的告警", "2026-11-01", "2026-11-30"),
            ("2026/02 release", "2026-02-01", "2026-02-28"),
            ("2025年12月结账", "2025-12-01", "2025-12-31"),
            ("2024年2月变更", "2024-02-01", "2024-02-29"),
            # Relative multi-unit
            ("近7天错误日志", "2026-12-23", "2026-12-29"),
            ("最近3天改动", "2026-12-27", "2026-12-29"),
            ("最近两周进展", "2026-12-16", "2026-12-29"),
            ("近1个月故障", "2026-11-29", "2026-12-29"),
            ("近1年总结", "2025-12-29", "2026-12-29"),
            ("past 7 days incidents", "2026-12-23", "2026-12-29"),
            ("last 2 weeks changes", "2026-12-16", "2026-12-29"),
            ("past 3 months bugs", "2026-09-29", "2026-12-29"),
            ("last 1 year audit", "2025-12-29", "2026-12-29"),
            # Unspaced ZH & named relative periods
            ("今天改了什么配置", "2026-12-29", "2026-12-29"),
            ("昨天部署的Redis端口", "2026-12-28", "2026-12-28"),
            ("前天提交的PR", "2026-12-27", "2026-12-27"),
            ("我本周改了哪些接口", "2026-12-28", "2027-01-03"),
            ("这周的测试结果", "2026-12-28", "2027-01-03"),
            ("我上周改了什么配置", "2026-12-21", "2026-12-27"),
            ("本月新增规则", "2026-12-01", "2026-12-31"),
            ("这个月数据库改动", "2026-12-01", "2026-12-31"),
            ("上个月底定的方案", "2026-11-01", "2026-11-30"),
            ("上月回滚原因", "2026-11-01", "2026-11-30"),
            ("本季度目标", "2026-10-01", "2026-12-31"),
            ("上季度复盘", "2026-07-01", "2026-09-30"),
            ("上个季度的问题", "2026-07-01", "2026-09-30"),
            ("今年架构升级", "2026-01-01", "2026-12-31"),
            ("去年踩过的坑", "2025-01-01", "2025-12-31"),
            ("前年选型决策", "2024-01-01", "2024-12-31"),
            # S-AB1 lookbehind recall cases
            ("昨天亮屏故障", "2026-12-28", "2026-12-28"),
            ("昨天气温骤降导致误报", "2026-12-28", "2026-12-28"),
            ("今年轻量级重构方案", "2026-01-01", "2026-12-31"),
            ("去年报了什么错误", "2025-01-01", "2025-12-31"),
            ("昨天线缆检测超时", "2026-12-28", "2026-12-28"),
            # EN named relative periods
            ("today config change", "2026-12-29", "2026-12-29"),
            ("yesterday outage root cause", "2026-12-28", "2026-12-28"),
            ("this week deploys", "2026-12-28", "2027-01-03"),
            ("last week benchmark", "2026-12-21", "2026-12-27"),
            ("this month metrics", "2026-12-01", "2026-12-31"),
            ("last month postgres migration", "2026-11-01", "2026-11-30"),
            ("this quarter OKRs", "2026-10-01", "2026-12-31"),
            ("last quarter latency", "2026-07-01", "2026-09-30"),
            ("this year roadmap", "2026-01-01", "2026-12-31"),
            ("last year incident", "2025-01-01", "2025-12-31"),
            # Explicit year markers
            ("2025年核心变更", "2025-01-01", "2025-12-31"),
            ("changes in 2024", "2024-01-01", "2024-12-31"),
        ]

        traps: list[str] = [
            # All B5 compound traps
            "目前天津节点故障",
            "提前天黑导致图像过暗",
            "目前天线增益异常",
            "售前天数统计口径",
            "删去年报数据",
            "除去年度预算",
            "脚本月度报表",
            "根本月度目标",
            "如今天津网络抖动",
            "当前天窗打开状态",
            "空前年轻的团队",
            "年龄超过限制",
            "年薪调整规则",
            "年假结算流程",
            "版本原本存在问题",
            "成本文本解析异常",
            "账本读本说明",
            "月份与月度报表",
            "周围周期性波动",
            "周转周报模板",
            "周年庆活动",
            # ASCII boundary / code / URL / numeric traps
            "may_fail retry policy",
            "last_error handling",
            "q1_flag toggle",
            "v2026 schema",
            "port 2026 listener",
            "端口 2026 占用",
            "PID 2025 exited",
            "line 1999 syntax error",
            "HTTP 2024 code",
            "latency 2026 ms",
            "margin 2026 px",
            "0x2026 bitmask",
            "check `2026-05-01` literal",
            "visit https://example.com/2026/05/01/post",
            "read ./logs/2026-05-01/app.log",
            "EVA S31 首页的视觉方案是什么",
            "Redis 端口",
            "today_count metric",
            "yesterday-dump.sql",
        ]

        total = len(positives) + len(traps)
        self.assertGreaterEqual(total, 80)

        hits = 0
        for q, exp_s, exp_e in positives:
            sp = extract_query_temporal_span(q, now=FIXED_NOW)
            if sp is not None and sp.start_iso.startswith(exp_s) and sp.end_iso.startswith(exp_e):
                hits += 1
            else:
                self.fail(f"Positive temporal case failed for {q!r}: expected ({exp_s}..{exp_e}), got {sp!r}")
        acc = hits / len(positives)
        self.assertGreaterEqual(acc, 0.95)

        trap_fps = []
        for tq in traps:
            sp = extract_query_temporal_span(tq, now=FIXED_NOW)
            if sp is not None:
                trap_fps.append((tq, sp))
        self.assertEqual(trap_fps, [], f"Trap false positives detected: {trap_fps}")

    def test_coerce_occurred_and_non_inverted_spans(self) -> None:
        self.assertEqual(coerce_occurred_iso("2026-06-01", role="start"), "2026-06-01T00:00:00+08:00")
        self.assertEqual(coerce_occurred_iso("2026-06-01", role="end"), "2026-06-01T23:59:59.999999+08:00")
        self.assertEqual(coerce_occurred_iso("not-a-date", role="end", strict=False), "")
        with self.assertRaises(ValueError):
            coerce_occurred_iso("not-a-date", role="end", strict=True)

        # Sparse occurred_end with later valid_from must NOT invert
        sparse = MemoryNote(
            note_id="m1",
            kind="episode",
            status="active",
            author="a",
            created_at="2026-12-01T00:00:00+08:00",
            valid_from="2026-12-01T00:00:00+08:00",
            related_sources=(),
            tags=(),
            text="t",
            file_path=Path("m1.md"),
            tokens=frozenset(),
            occurred_start="",
            occurred_end="2026-06-01T23:59:59.999999+08:00",
        )
        sp = note_event_span(sparse)
        assert sp is not None
        self.assertEqual(sp, ("2026-06-01T23:59:59.999999+08:00", "2026-06-01T23:59:59.999999+08:00"))
        ms, me = merge_occurred_spans([sparse])
        self.assertEqual(ms, "2026-06-01T23:59:59.999999+08:00")
        self.assertEqual(me, "")


class TestBiTemporalRecallAndParity(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self._saved = {
            k: os.environ.get(k)
            for k in ("WCTX_MEMORY_TEMPORAL", "WCTX_MEMORY_TEMPORAL_BOOST", "WCTX_MEMORY_AS_OF_STRICT")
        }
        for k in self._saved:
            os.environ.pop(k, None)

    def tearDown(self) -> None:
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._td.cleanup()

    def _rewrite_fm_dates(self, note: MemoryNote, **updates: str) -> None:
        raw = note.file_path.read_text(encoding="utf-8")
        for k, v in updates.items():
            import re

            if re.search(rf"^{k}:", raw, flags=re.M):
                raw = re.sub(rf"^{k}:.*$", f'{k}: "{v}"', raw, flags=re.M)
            else:
                raw = raw.replace("---\n\n", f'{k}: "{v}"\n---\n\n', 1)
        note.file_path.write_text(raw, encoding="utf-8")

    def test_occurred_micros_as_of_and_chunked_no_crowding(self) -> None:
        mem_root = self.root / "mem_t"
        eng = MemoryEngine(mem_root, flat_layout=False)

        # Date-only occurred_end preserves .999999+08:00 in to_dict()
        n_old, _ = eng.save(
            "Payment gateway uses legacy-zebra endpoint",
            kind="episode",
            scope="global",
            occurred_start="2026-06-01",
            occurred_end="2026-06-01",
        )
        d = n_old.to_dict()
        self.assertEqual(d["occurred_start"], "2026-06-01T00:00:00+08:00")
        self.assertEqual(d["occurred_end"], "2026-06-01T23:59:59.999999+08:00")

        # Superseded on 2026-06-15
        n_new, _ = eng.save(
            "Payment gateway uses modern-zebra endpoint",
            kind="episode",
            scope="global",
            supersedes=n_old.note_id,
        )
        self._rewrite_fm_dates(
            n_old,
            created_at="2026-06-01T10:00:00+08:00",
            valid_from="2026-06-01T10:00:00+08:00",
            valid_until="2026-06-15T12:00:00+08:00",
        )
        self._rewrite_fm_dates(
            n_new,
            created_at="2026-06-15T12:00:00+08:00",
            valid_from="2026-06-15T12:00:00+08:00",
        )

        # Legacy retired note with EMPTY valid_until must be excluded under as_of
        n_leg, _ = eng.save("Payment gateway zebra ghost", kind="fact", scope="global")
        self._rewrite_fm_dates(
            n_leg,
            status="consolidated",
            created_at="2026-05-01T00:00:00+08:00",
            valid_from="2026-05-01T00:00:00+08:00",
            valid_until="",
        )

        # Flood with 150 newer matching active notes (> limit=80) to prove chunked FTS5 avoids crowding
        (mem_root / "global").mkdir(parents=True, exist_ok=True)
        for i in range(150):
            p = mem_root / "global" / f"mem-20261201-000000-{i:06x}.md"
            p.write_text(
                "---\n"
                f'id: "mem-20261201-000000-{i:06x}"\n'
                'kind: "fact"\n'
                'scope: "global"\n'
                'status: "active"\n'
                'author: "seed"\n'
                'created_at: "2026-12-01T10:00:00+08:00"\n'
                'updated_at: "2026-12-01T10:00:00+08:00"\n'
                'valid_from: "2026-12-01T10:00:00+08:00"\n'
                "---\n\n"
                f"Payment gateway zebra filler note number {i}.\n",
                encoding="utf-8",
            )
        eng.rebuild_index()

        # Same-day date-only as_of="2026-06-01" finds n_old, excludes n_new & n_leg & all 150 fillers
        hist = eng.recall("Payment gateway zebra", as_of="2026-06-01", limit=10)
        ids = [n.note_id for n, _ in hist]
        self.assertEqual(ids, [n_old.note_id])

        # Time window query with include_history=True finds superseded n_old via occurred_start/occurred_end
        win = eng.recall("Payment gateway", time_from="2026-06-01", time_to="2026-06-01", include_history=True, limit=10)
        self.assertIn(n_old.note_id, [n.note_id for n, _ in win])
        # Without include_history or as_of, superseded n_old is excluded
        win_active = eng.recall("Payment gateway", time_from="2026-06-01", time_to="2026-06-01", limit=10)
        self.assertNotIn(n_old.note_id, [n.note_id for n, _ in win_active])

        # Invalid as_of raises ValueError
        with self.assertRaises(ValueError):
            eng.recall("zebra", as_of="not-a-date")

        # WCTX_MEMORY_TEMPORAL=0 disables as_of cleanly
        os.environ["WCTX_MEMORY_TEMPORAL"] = "0"
        with self.assertRaises(ValueError):
            eng.recall("zebra", as_of="2026-06-01")

    def test_episode_decay_anchor_and_broker_no_boost(self) -> None:
        mem_root = self.root / "memory"
        eng = MemoryEngine(mem_root, flat_layout=False)

        # Seed unrelated notes so BM25 IDF for "unicorn outage" stays positive above DEFAULT_RECALL_MIN_SCORE
        for i in range(12):
            eng.save(f"Background catalog item alpha-{i} for indexing tests", kind="fact", scope="global", auto_merge=False)
        old_ep, _ = eng.save(
            "Cluster unicorn outage resolved",
            kind="episode",
            scope="global",
            occurred_start="2025-01-01",
            occurred_end="2025-01-01",
        )
        new_ep, _ = eng.save(
            "Cluster unicorn outage resolved",
            kind="episode",
            scope="global",
            auto_merge=False,
            occurred_start="2026-12-28",
            occurred_end="2026-12-28",
        )
        # Same created_at (today), different occurred_start -> new_ep ranks strictly higher due to decay anchor
        hits = eng.recall("Cluster unicorn outage")
        self.assertEqual([n.note_id for n, _ in hits], [new_ep.note_id, old_ep.note_id])
        self.assertGreater(hits[0][1], hits[1][1])

        # Broker hard-passes temporal_boost=False even when WCTX_MEMORY_TEMPORAL_BOOST=1
        os.environ["WCTX_MEMORY_TEMPORAL_BOOST"] = "1"
        broker = MemoryBroker(config_dir=self.root, engine=eng)
        with patch.object(eng, "recall", wraps=eng.recall) as spy:
            broker.fusion_lookup("yesterday unicorn outage")
            self.assertTrue(spy.called)
            self.assertIs(spy.call_args.kwargs.get("temporal_boost"), False)

    def test_vault_cli_mcp_parity_and_temporal_hint(self) -> None:
        cfg_dir = self.root / "cfg"
        vault_dir = self.root / "v1"
        init_vault(vault_dir, name="v1", layout="en")
        vs = MemoryStore(vault_dir)
        vn = vs.remember("Vault zebra v1 config", kind="insight", occurred_start="2026-08-01", occurred_end="2026-08-02")
        self.assertEqual(vn.occurred_start, "2026-08-01T00:00:00+08:00")
        vh = vs.recall("zebra", time_from="2026-08-01", time_to="2026-08-02")
        self.assertEqual([n.note_id for n, _ in vh], [vn.note_id])

        # MCP save & recall + temporal_hint
        svc = GlobalMemoryService(config_dir=cfg_dir)
        sres = svc.tool_save({
            "text": "Deployment phoenix config v1",
            "kind": "episode",
            "scope": "global",
            "occurred_start": "2026-10-01",
            "occurred_end": "2026-10-01",
        })
        self.assertTrue(sres["saved"])
        rres = svc.tool_recall({"query": "上周 phoenix 配置"})
        self.assertIn("temporal_hint", rres)
        self.assertEqual(rres["temporal_hint"]["matched"], "上周")

        # CLI save & recall
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main([
                "memory", "save", "-t", "CLI temporal check note",
                "--occurred-start", "2026-09-10", "--occurred-end", "2026-09-11",
                "--session-id", "cli-s1", "--config-dir", str(cfg_dir),
            ])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["memory"]["occurred_start"], "2026-09-10T00:00:00+08:00")

        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = cli_main([
                "memory", "recall", "CLI temporal check",
                "--time-from", "2026-09-10", "--time-to", "2026-09-11",
                "--config-dir", str(cfg_dir),
            ])
        self.assertEqual(rc2, 0)
        self.assertEqual(json.loads(buf2.getvalue())["count"], 1)

    def test_floor_first_monotonic_and_500_note_p95_latency(self) -> None:
        mem_root = self.root / "mem_perf"
        (mem_root / "global").mkdir(parents=True, exist_ok=True)
        for i in range(500):
            p = mem_root / "global" / f"mem-20261201-010000-{i:06x}.md"
            p.write_text(
                "---\n"
                f'id: "mem-20261201-010000-{i:06x}"\n'
                'kind: "fact"\n'
                'scope: "global"\n'
                'status: "active"\n'
                'author: "bench"\n'
                'created_at: "2026-12-01T10:00:00+08:00"\n'
                'updated_at: "2026-12-01T10:00:00+08:00"\n'
                "---\n\n"
                f"Service module-{i} handles routing traffic on shard-{i % 10}.\n",
                encoding="utf-8",
            )
        eng = MemoryEngine(mem_root, flat_layout=False)
        eng.rebuild_index()
        # Warm cache
        eng.recall("routing traffic shard-3", record_access=False)
        lat_ms: list[float] = []
        for k in range(30):
            t0 = time.perf_counter()
            hits = eng.recall(f"routing traffic shard-{k % 10}", record_access=False)
            lat_ms.append((time.perf_counter() - t0) * 1000.0)
            # Check strict score monotonicity
            scores = [sc for _, sc in hits]
            self.assertEqual(scores, sorted(scores, reverse=True))
        p95 = sorted(lat_ms)[int(len(lat_ms) * 0.95) - 1]
        med = statistics.median(lat_ms)
        self.assertLess(p95, 30.0, f"Hot recall p95 too slow: {p95:.2f}ms (median={med:.2f}ms)")

    def test_mixed_floor_monotonic_and_subfloor_no_suppress(self) -> None:
        os.environ["WCTX_MEMORY_TEMPORAL_BOOST"] = "1"
        mem_root = self.root / "mem_mixed"
        eng = MemoryEngine(mem_root, flat_layout=False)
        n_sub, _ = eng.save("Token quartz subfloor active note", kind="fact", scope="global", auto_merge=False)
        import datetime as _dt
        from wiki_context.time_utils import SHANGHAI_TZ

        yday_iso = (_dt.datetime.now(SHANGHAI_TZ).date() - _dt.timedelta(days=1)).isoformat()
        n_boost, _ = eng.save(
            "Token quartz temporal note",
            kind="episode",
            scope="global",
            auto_merge=False,
            occurred_start=yday_iso,
            occurred_end=yday_iso,
        )
        n_fb, _ = eng.save("Exact substring token quartz fallback", kind="fact", scope="global", auto_merge=False)
        # Mock FTS5: n_sub is below 0.04 floor (must be dropped and NOT suppress fallback);
        # n_boost has 0.012 boost floor and survives with low score (must NOT cap n_fb's 0.04 tier).
        with patch.object(eng, "_fts_probe_scores", return_value={n_sub.note_id: 0.015, n_boost.note_id: 0.015}):
            hits = eng.recall("yesterday quartz", limit=2, temporal_boost=True, record_access=False)
        # Also verify explicit substring fallback works without suppressing via sub-floor hit
        with patch.object(eng, "_fts_probe_scores", return_value={n_sub.note_id: 0.015, n_boost.note_id: 0.015}):
            hits2 = eng.recall("token quartz", limit=1, temporal_boost=False, record_access=False)
        self.assertEqual([n.note_id for n, _ in hits2], [n_fb.note_id])
        self.assertEqual([sc for _, sc in hits], sorted((sc for _, sc in hits), reverse=True))
        with patch.object(eng, "_fts_probe_scores", return_value={n_sub.note_id: 0.015, n_boost.note_id: 0.015}):
            # Under temporal_boost=True with date-matching n_boost, n_fb matches substring only if query is in hay
            n_fb2, _ = eng.save("Note about yesterday quartz config", kind="fact", scope="global", auto_merge=False)
            hits3 = eng.recall("yesterday quartz", limit=5, temporal_boost=True, record_access=False)
        ids3 = [n.note_id for n, _ in hits3]
        scores3 = [sc for _, sc in hits3]
        self.assertNotIn(n_sub.note_id, ids3)
        self.assertIn(n_boost.note_id, ids3)
        self.assertIn(n_fb2.note_id, ids3)
        self.assertEqual(scores3, sorted(scores3, reverse=True))
        self.assertLess(ids3.index(n_fb2.note_id), ids3.index(n_boost.note_id))

    def test_default_on_stripping_intra_window_and_no_ui_switches(self) -> None:
        from wiki_context.memory_mcp import MEMORY_TOOLS_SPEC
        from wiki_context.memory_temporal import strip_query_temporal_span

        # Inner-edge-only offset-safe stripping preserves CJK words & outer EN prepositions
        strip_cases = [
            ("2026年 内部网络", "内部网络"),
            ("去年 中间件故障", "中间件故障"),
            ("去年 初始化异常", "初始化异常"),
            ("去年 前后端联调", "前后端联调"),
            ("今年 左右声道问题", "左右声道问题"),
            ("2026年 期间费用核算", "期间费用核算"),
            ("2026年 的确出错", "的确出错"),
            ("2026-06-01 log in", "log in"),
            ("2026-06-01 turn on", "turn on"),
            ("去年Q2的故障", "故障"),
            ("check `2026-06-01` for 2026-06-01 outage", "check `2026-06-01` outage"),
            ("上周报表导出修复", "报表导出修复"),
        ]
        for q, expected in strip_cases:
            sp = extract_query_temporal_span(q, now=FIXED_NOW)
            assert sp is not None, f"Expected span for {q!r}"
            self.assertEqual(strip_query_temporal_span(q, sp), expected, f"Mismatch for {q!r}")

        # 周报 masking: 上周报表 parses 上周, while 本周报模板 and 周转周报模板 stay masked
        self.assertIsNotNone(extract_query_temporal_span("上周报表导出修复", now=FIXED_NOW))
        self.assertIsNone(extract_query_temporal_span("本周报模板", now=FIXED_NOW))
        self.assertIsNone(extract_query_temporal_span("周转周报模板", now=FIXED_NOW))

        # Default-ON temporal recall (no env var, no kwarg) preserves intra-window recency order
        os.environ.pop("WCTX_MEMORY_TEMPORAL_BOOST", None)
        mem_root = self.root / "mem_def_on"
        eng = MemoryEngine(mem_root, flat_layout=False)
        for i in range(12):
            eng.save(f"Background catalog entry {i} for idf stability", kind="fact", scope="global", auto_merge=False)
        n_jan, _ = eng.save(
            "Gateway latency tuning reduced p99 in winter.",
            kind="episode",
            scope="global",
            auto_merge=False,
            occurred_start="2026-01-05",
            occurred_end="2026-01-05",
        )
        n_dec, _ = eng.save(
            "Gateway latency tuning reduced p99 in winter.",
            kind="episode",
            scope="global",
            auto_merge=False,
            occurred_start="2026-12-20",
            occurred_end="2026-12-20",
        )
        hits = eng.recall("今年 gateway latency tuning", scope="all", limit=5, record_access=False)
        self.assertEqual([n.note_id for n, _ in hits[:2]], [n_dec.note_id, n_jan.note_id])
        self.assertGreater(hits[0][1], hits[1][1])

        # MCP schema no longer exposes opt-in temporal_boost; CLI recall no longer exposes --temporal-boost
        rec_tool = next(t for t in MEMORY_TOOLS_SPEC if t["name"] == "memory_recall")
        self.assertNotIn("temporal_boost", rec_tool["inputSchema"]["properties"])
        cfg_dir = self.root / "cfg_noswitch"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["memory", "recall", "gateway", "--config-dir", str(cfg_dir)])
        self.assertEqual(rc, 0)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                cli_main(["memory", "recall", "gateway", "--temporal-boost", "--config-dir", str(cfg_dir)])


if __name__ == "__main__":
    unittest.main()
