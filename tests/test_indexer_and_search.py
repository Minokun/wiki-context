"""Tests for table-aware sub-chunking, duplicate folding, and SQLite FTS5 parity."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.config import VaultConfig  # noqa: E402
from wiki_context.console import ConsoleState  # noqa: E402
from wiki_context.indexer import _compute_primary_signature, check_index, rebuild_index, split_markdown_sections  # noqa: E402
from wiki_context.mcp_server import KBService  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.search import BM25Index, route, tokenize_query  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


class TestIndexerAndSearch(unittest.TestCase):
    def test_table_subchunking_preserves_header(self):
        rows = ["| ID | Parameter | Threshold |", "| --- | --- | --- |"]
        for i in range(1, 220):
            rows.append(f"| R{i:03d} | Param-{i} | {i * 10}ms |")
        md = "# Long Spec\n\n" + "\n".join(rows) + "\n"
        chunks = split_markdown_sections(md)
        self.assertGreaterEqual(len(chunks), 2)
        for c in chunks:
            self.assertIn("| ID | Parameter | Threshold |", c["table_header"])

    def test_duplicate_folding_and_sqlite_memory_parity(self):
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "vault"
            init_vault(v)
            body = "# Network Timeout\n\nKeepalive idle timeout is 75 seconds under RFC-9110.\n"
            (v / "sources" / "net.md").write_text(body, encoding="utf-8")
            (v / "sources" / "net (1).md").write_text(body, encoding="utf-8")
            (v / "sources" / "auth.md").write_text("# Auth\n\nJWT rotation every 3600s.\n", encoding="utf-8")

            res = sync_vault(v)
            self.assertEqual(res["index"]["duplicate_docs"], 1)

            ok, _ = check_index(v, deep=True)
            self.assertTrue(ok)

            idx_sql = BM25Index(v, backend="sqlite")
            idx_mem = BM25Index(v, backend="memory")
            try:
                h_sql = idx_sql.search("RFC-9110 keepalive timeout", k=5)
                h_mem = idx_mem.search("RFC-9110 keepalive timeout", k=5)
                self.assertEqual([x["source"] for x in h_sql], [x["source"] for x in h_mem])
                self.assertEqual(h_sql[0]["source"], "sources/net.md")
            finally:
                idx_sql.close()
                idx_mem.close()

    def test_bilingual_tokenizer_and_router(self):
        toks_zh, _ = tokenize_query("系统的背景和需求吧？")
        self.assertNotIn("求吧", toks_zh)
        bar_toks, _ = tokenize_query("网吧")
        self.assertIn("网吧", bar_toks)

        self.assertEqual(route("What is the default timeout?")["mode"], "fact")
        self.assertEqual(route("Compare architecture A versus B and list all trade-offs")["mode"], "complex")
        self.assertEqual(route("请大致讲解一下系统整体方案")["mode"], "complex")

    def test_sqlite_read_pool_bounded_under_thread_reuse_and_concurrency(self):
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "pool-vault"
            init_vault(v)
            (v / "sources" / "net.md").write_text(
                "# Network Timeout\n\nKeepalive idle timeout is 75 seconds under RFC-9110.\n",
                encoding="utf-8",
            )
            sync_vault(v)

            idx = BM25Index(v, backend="sqlite")
            try:
                # 40 sequential short-lived threads: pooled connection is reused instead of leaking per-ident handles
                for _ in range(40):
                    t = threading.Thread(target=lambda: idx.search("RFC-9110 keepalive", k=3))
                    t.start()
                    t.join()
                self.assertEqual(len(idx._all_cons), 1)

                # 24 concurrent threads: total created connections must remain bounded by MAX_READ_POOL_SIZE
                barrier = threading.Barrier(24)
                errs: list[BaseException] = []

                def worker() -> None:
                    try:
                        barrier.wait(timeout=5.0)
                        hits = idx.search("RFC-9110 keepalive", k=3)
                        assert hits and hits[0]["source"] == "sources/net.md"
                    except BaseException as exc:  # pragma: no cover
                        errs.append(exc)

                threads = [threading.Thread(target=worker) for _ in range(24)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.assertFalse(errs, errs)
                self.assertGreaterEqual(len(idx._all_cons), 1)
                self.assertLessEqual(len(idx._all_cons), BM25Index.MAX_READ_POOL_SIZE)
            finally:
                idx.close()
            self.assertEqual(len(idx._all_cons), 0)

    def test_fast_wiki_only_incremental_reindex_preserves_primary_and_passes_deep_check(self):
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "fast-wiki"
            init_vault(v, name="FastWikiKB", layout="zh")
            (v / "史料" / "spec.md").write_text(
                "# 网关规范\n\n默认超时时间为 750ms，限流返回 HTTP-429。\n",
                encoding="utf-8",
            )
            r1 = sync_vault(v)
            self.assertFalse(r1["index"].get("wiki_only_refresh", False))
            gen1 = r1["index"]["generation_id"]

            # Modify ONLY Layer-3 `知识库/*.md` without touching `史料/` or `史料_md/`
            (v / "知识库" / "网关专题.md").write_text(
                '---\ntitle: "网关专题"\ntype: synthesis\nstatus: draft\nupdated: 2026-11-24\n'
                "sources:\n  - 史料/spec.md\n---\n\n# 网关专题\n\n## 概览\n\n边缘网关熔断阈值为 95%。\n",
                encoding="utf-8",
            )
            r2 = rebuild_index(v)
            self.assertTrue(r2.get("wiki_only_refresh"), r2)
            self.assertNotEqual(r2["generation_id"], gen1)
            self.assertEqual(r2["docs"], 1)
            self.assertEqual(r2["wiki_docs"], 2)

            ok, msgs = check_index(v, deep=True)
            self.assertTrue(ok, msgs)

            idx = BM25Index(v, backend="sqlite")
            try:
                l2_hits = idx.search("HTTP-429 750ms", k=3)
                self.assertTrue(l2_hits and l2_hits[0]["source"] == "史料/spec.md")
                w_hits = idx.search_wiki("边缘网关熔断阈值 95%", k=3)
                self.assertTrue(w_hits and w_hits[0]["source"] == "知识库/网关专题.md")
            finally:
                idx.close()

            # F1 regression: corrupted previous-gen bm25.sqlite must fall back cleanly to full rebuild
            gen2 = r2["generation_id"]
            (v / "史料_md" / ".index" / gen2 / "bm25.sqlite").write_bytes(b"NOT A SQLITE DB")
            (v / "知识库" / "网关专题2.md").write_text(
                '---\ntitle: "网关专题2"\ntype: synthesis\nstatus: draft\nupdated: 2026-11-24\n'
                "sources:\n  - 史料/spec.md\n---\n\n# 网关专题2\n\n## 概览\n\n降级后完整重建成功。\n",
                encoding="utf-8",
            )
            r3 = rebuild_index(v)
            self.assertFalse(r3.get("wiki_only_refresh", False))
            self.assertEqual(r3["wiki_docs"], 3)
            ok3, msgs3 = check_index(v, deep=True)
            self.assertTrue(ok3, msgs3)

    def test_storage_bytes_in_summary_status_and_console_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            v = root / "vault"
            init_vault(v, name="size-test", layout="zh")
            src_a = v / "史料" / "guide.md"
            src_a.write_text("Hello " * 50, encoding="utf-8")
            (v / "史料" / ".hidden.txt").write_text("ignored hidden file", encoding="utf-8")
            expected_src_bytes = src_a.stat().st_size

            sync_vault(v)
            summary = rebuild_index(v)
            self.assertEqual(summary["source_bytes"], expected_src_bytes)
            self.assertGreater(summary["workspace_bytes"], 0)

            svc = KBService(v)
            try:
                st = svc.tool_status()
                self.assertEqual(st["source_bytes"], expected_src_bytes)
                self.assertGreater(st["workspace_bytes"], 0)
            finally:
                svc.close()

            # Simulate legacy summary.json without source_bytes/workspace_bytes
            sum_path = v / "史料_md" / ".index" / "summary.json"
            gen_sum_path = v / "史料_md" / ".index" / summary["generation_id"] / "summary.json"
            for sp in (sum_path, gen_sum_path):
                data = json.loads(sp.read_text(encoding="utf-8"))
                data.pop("source_bytes", None)
                data.pop("workspace_bytes", None)
                sp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

            cfg_dir = root / "cfg"
            home_dir = root / "home"
            home_dir.mkdir(parents=True, exist_ok=True)
            state = ConsoleState(
                config_dir=cfg_dir,
                extra_vault_specs={"size-test": v},
                client_home=home_dir,
                enable_watcher=False,
            )
            try:
                rows = state.list_vaults_detailed()
                matched = [r for r in rows if r["id"] == "size-test"]
                self.assertEqual(len(matched), 1)
                self.assertEqual(matched[0]["source_bytes"], expected_src_bytes)
                self.assertGreater(matched[0]["workspace_bytes"], 0)
            finally:
                state.close()

    def test_failed_timestamp_change_does_not_change_primary_signature(self):
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "vault"
            init_vault(v, name="SigTest")
            cfg = VaultConfig.load(v)
            (cfg.sources_root / "ok.md").write_text("# OK\n\nBody.\n", encoding="utf-8")
            sync_vault(v)
            failed_p = cfg.mirrors_root / ".failed.json"
            failed_p.write_text(
                json.dumps(
                    {
                        "empty.csv": {
                            "error": "Extraction returned empty/unusable output",
                            "at": "2026-12-16T10:00:00+08:00",
                            "hash": "abc",
                        }
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            sig1 = _compute_primary_signature(cfg)
            failed_p.write_text(
                json.dumps(
                    {
                        "empty.csv": {
                            "error": "Extraction returned empty/unusable output",
                            "at": "2026-12-16T14:30:00+08:00",
                            "hash": "abc",
                        }
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            sig2 = _compute_primary_signature(cfg)
            self.assertEqual(sig1, sig2)


if __name__ == "__main__":
    unittest.main()
