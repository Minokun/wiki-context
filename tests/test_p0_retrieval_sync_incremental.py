"""Deterministic regression tests for P0 trio:
1. Cross-city entity conflict guard & numeric/unit spacing normalization
2. Client auto-reload & multi-remote overwrite protections (DSH/hub/legacy/bridge/wiki-dingtalk)
3. Incremental Layer-2 SQLite FTS5 delta updates, exact parity, fallback & JSONL hardlink dedup
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import wiki_context  # noqa: E402
from wiki_context import clients, console  # noqa: E402
from wiki_context.context import (  # noqa: E402
    _blob_has_other_project,
    _blob_matches_project,
    _extract_explicit_project_markers,
)
from wiki_context.indexer import check_index, rebuild_index  # noqa: E402
from wiki_context.mcp_server import KBService  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.search import BM25Index, tokenize, tokenize_query  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


class TestP0EntityGuardAndSpacing(unittest.TestCase):
    def test_extract_markers_handles_spaces_and_full_transit_names(self) -> None:
        for q, expected in (
            ("深圳17号线招标文件", {("深圳", "17号线")}),
            ("深圳 17 号线 招标文件", {("深圳", "17号线")}),
            ("深圳市城市轨道交通17号线工程", {("深圳", "17号线")}),
            ("北京市轨道交通 17 号线", {("北京", "17号线")}),
            ("对比深圳17号线和北京17号线", {("深圳", "17号线"), ("北京", "17号线")}),
        ):
            m = _extract_explicit_project_markers(q)
            self.assertEqual(m["lines"], expected, q)

        # Generic transit phrase alone must NOT emit bogus city like "轨道交通"
        m_gen = _extract_explicit_project_markers("城市轨道交通17号线直流开关柜")
        self.assertEqual(m_gen["lines"], set())

    def test_blob_has_other_project_catches_same_line_different_city(self) -> None:
        sz17 = _extract_explicit_project_markers("深圳17号线招标文件")
        self.assertTrue(_blob_has_other_project("北京市轨道交通17号线工程招标文件", sz17))
        self.assertTrue(_blob_has_other_project("史料/市场部/B北京/20190506 北京17号线/17号线招标文件.pdf", sz17))
        self.assertFalse(_blob_has_other_project("深圳市城市轨道交通 17 号线工程招标文件", sz17))
        self.assertTrue(_blob_matches_project("深圳市城市轨道交通 17 号线工程招标文件", sz17))

        # Multi-city comparison query must NOT flag either requested city as conflicting
        both = _extract_explicit_project_markers("深圳17号线和北京17号线对比")
        self.assertFalse(_blob_has_other_project("北京17号线招标文件", both))
        self.assertFalse(_blob_has_other_project("深圳17号线招标文件", both))

    def test_context_demotes_wrong_city_and_emits_note_when_target_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "vault-city"
            init_vault(v, name="MarketTest", layout="zh")
            bj = v / "史料" / "B北京" / "北京17号线招标文件.md"
            bj.parent.mkdir(parents=True, exist_ok=True)
            bj.write_text("# 北京17号线招标文件\n\n北京市轨道交通17号线工程直流牵引供电招标采购。\n" * 6, encoding="utf-8")
            sync_vault(v)
            svc = KBService(v)
            try:
                res = svc.tool_context({"question": "深圳17号线招标文件"})
                notes = res.get("boundary_notes") or []
                ctx_md = res.get("context_markdown") or ""
                self.assertTrue(
                    any("深圳17号线" in str(n) for n in notes) or "未在当前库中找到与「深圳17号线」" in ctx_md,
                    f"Expected conflict/missing city warning note, got notes={notes!r}",
                )
            finally:
                svc.close()

    def test_context_prefers_matching_city_when_both_exist(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "vault-both"
            init_vault(v, name="BothCities", layout="zh")
            bj = v / "史料" / "B北京" / "北京17号线招标文件.md"
            sz = v / "史料" / "S深圳" / "深圳17号线招标文件.md"
            bj.parent.mkdir(parents=True, exist_ok=True)
            sz.parent.mkdir(parents=True, exist_ok=True)
            bj.write_text("# 北京17号线招标文件\n\n" + ("招标文件 直流牵引供电 17号线 " * 25), encoding="utf-8")
            sz.write_text("# 深圳17号线招标文件\n\n深圳市轨道交通17号线直流牵引供电招标采购，35 kV 开关柜。", encoding="utf-8")
            sync_vault(v)
            svc = KBService(v)
            try:
                res = svc.tool_context({"question": "深圳 17 号线 招标文件"})
                phits = res.get("primary_hits") or []
                self.assertTrue(phits and "深圳17号线" in phits[0]["source"], phits[:3])
            finally:
                svc.close()

    def test_numeric_unit_spacing_tokenization(self) -> None:
        self.assertIn("35kv", tokenize("35 kV 开关柜"))
        self.assertIn("1500v", tokenize("1500 V 直流"))
        toks, grps = tokenize_query("35 kV 开关柜")
        self.assertIn("35kv", toks)
        self.assertTrue(any("35kv" in g for g in grps))


class TestP0ClientSyncPreservation(unittest.TestCase):
    def _make_local_vault(self, base: Path, vid: str) -> Path:
        vp = base / vid
        init_vault(vp, name=vid, layout="zh")
        (vp / "史料" / "doc.md").write_text("# Doc\nContent.\n", encoding="utf-8")
        sync_vault(vp)
        return vp

    def test_dsh_partial_sync_preserves_remote_bridge_token_without_exposing_in_inspect(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            cfg = root / "cfg"
            cfg.mkdir(parents=True, exist_ok=True)
            (home / ".dsh").mkdir(parents=True, exist_ok=True)
            lv = self._make_local_vault(root / "vaults", "wiki-local")

            clients.sync_client_mcp_config(
                "dsh",
                [
                    {"server_name": "wiki-local", "mode": "stdio", "vault_path": str(lv)},
                    {"server_name": "wiki-remote", "mode": "bridge", "url": "http://gw:8090/mcp/wiki", "token": "tok_secret_xyz"},
                    {"server_name": "market", "mode": "bridge", "url": "http://gw:8090/mcp/market", "token": "tok_secret_mkt"},
                ],
                remove_unlisted_wctx=True,
                home=home,
                sync_magpie=False,
                sync_triggers=False,
                config_dir=cfg,
            )
            # Partial update adding ONLY wiki-memory must preserve wiki-remote & market with tokens
            clients.sync_client_mcp_config(
                "dsh",
                [{"server_name": "wiki-memory", "mode": "memory", "config_dir": str(cfg)}],
                remove_unlisted_wctx=False,
                home=home,
                sync_magpie=False,
                sync_triggers=False,
                config_dir=cfg,
            )
            dsh_path = clients.CLIENT_BY_ID["dsh"].config_path(home)
            raw = dsh_path.read_text(encoding="utf-8")
            self.assertIn("tok_secret_xyz", raw)
            self.assertIn("tok_secret_mkt", raw)
            insp = {c["id"]: c for c in clients.inspect_all_clients(home=home)}["dsh"]
            self.assertEqual(sorted(insp["configured_servers"].keys()), ["market", "wiki-local", "wiki-memory", "wiki-remote"])
            # Secret token must NOT leak through inspect_all_clients
            for info in insp["configured_servers"].values():
                self.assertNotIn("token", info)

    def test_auto_reload_preserves_market_dingtalk_bridge_and_topology(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            cfg = root / "cfg"
            cfg.mkdir(parents=True, exist_ok=True)
            (home / ".dsh").mkdir(parents=True, exist_ok=True)
            lv = self._make_local_vault(root / "vaults", "wiki-local")
            (cfg / "console.json").write_text(json.dumps({
                "version": 1,
                "vaults": [
                    {"id": "wiki-local", "kind": "local", "name": "Local", "path": str(lv), "layout": "zh"},
                    {"id": "wiki-remote", "kind": "remote", "remote_vault_id": "wiki", "name": "Wiki", "gateway_url": "http://gw:8090", "layout": "zh"},
                ],
                "last_synced_engine_version": "0.8.7",
                "client_mcp_topology": "hub",
                "memory_mcp_enabled": True,
            }), encoding="utf-8")
            (cfg / "remotes.json").write_text(json.dumps({
                "version": 2,
                "credentials": {"wiki-remote": {"token": "tok_shared"}},
                "nodes": {},
            }), encoding="utf-8")

            clients.sync_client_mcp_config(
                "dsh",
                [
                    {"server_name": "wiki-local", "mode": "stdio", "vault_path": str(lv)},
                    {"server_name": "wiki-remote", "mode": "bridge", "url": "http://gw:8090/mcp/wiki", "token": "tok_shared"},
                    {"server_name": "market", "mode": "bridge", "url": "http://gw:8090/mcp/market", "token": "tok_shared"},
                    {"server_name": "wiki-dingtalk", "mode": "dingtalk", "config_dir": str(cfg)},
                ],
                remove_unlisted_wctx=True,
                home=home,
                sync_magpie=False,
                sync_triggers=False,
                config_dir=cfg,
            )
            state = console.ConsoleState(config_dir=cfg, client_home=home, enable_watcher=False)
            try:
                res = state.auto_reload_after_upgrade(force=True)
                self.assertEqual(res["reloaded"], ["dsh"])
            finally:
                state.close()

            insp = {c["id"]: c for c in clients.inspect_all_clients(home=home)}["dsh"]["configured_servers"]
            self.assertEqual(sorted(insp.keys()), ["market", "wiki-dingtalk", "wiki-local", "wiki-remote"])
            self.assertEqual(insp["wiki-remote"]["mode"], "bridge")
            self.assertEqual(insp["market"]["mode"], "bridge")
            self.assertEqual(insp["wiki-remote"]["version"], 2)

            # Also verify hub client stays hub even if console.json omits client_mcp_topology
            clients.sync_client_mcp_config(
                "dsh",
                [
                    {"server_name": "wiki-kb", "mode": "hub", "config_dir": str(cfg)},
                    {"server_name": "wiki-memory", "mode": "memory", "config_dir": str(cfg)},
                ],
                remove_unlisted_wctx=True,
                home=home,
                sync_magpie=False,
                sync_triggers=False,
                config_dir=cfg,
            )
            cdata = json.loads((cfg / "console.json").read_text(encoding="utf-8"))
            cdata.pop("client_mcp_topology", None)
            cdata["last_synced_engine_version"] = "0.8.7"
            (cfg / "console.json").write_text(json.dumps(cdata), encoding="utf-8")
            state2 = console.ConsoleState(config_dir=cfg, client_home=home, enable_watcher=False)
            try:
                state2.auto_reload_after_upgrade(force=False)
            finally:
                state2.close()
            insp2 = {c["id"]: c for c in clients.inspect_all_clients(home=home)}["dsh"]["configured_servers"]
            self.assertEqual(sorted(insp2.keys()), ["wiki-kb", "wiki-memory"])

    def test_connect_remote_gateway_sync_preserves_unlisted_and_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            cfg = root / "cfg"
            cfg.mkdir(parents=True, exist_ok=True)
            (home / ".dsh").mkdir(parents=True, exist_ok=True)
            (cfg / "console.json").write_text(json.dumps({
                "version": 1,
                "vaults": [
                    {"id": "wiki-remote", "kind": "remote", "remote_vault_id": "wiki", "name": "Wiki", "gateway_url": "http://gw-a:8090", "layout": "zh"},
                ],
                "last_synced_engine_version": wiki_context.__version__,
                "client_mcp_topology": "legacy",
            }), encoding="utf-8")
            (cfg / "remotes.json").write_text(json.dumps({
                "version": 2,
                "credentials": {"wiki-remote": {"token": "tok_a"}},
                "nodes": {},
            }), encoding="utf-8")
            clients.sync_client_mcp_config(
                "dsh",
                [
                    {"server_name": "wiki-remote", "mode": "bridge", "url": "http://gw-a:8090/mcp/wiki", "token": "tok_a"},
                    {"server_name": "custom-other", "mode": "bridge", "url": "http://gw-b:8090/mcp/other", "token": "tok_b"},
                ],
                remove_unlisted_wctx=True,
                home=home,
                sync_magpie=False,
                sync_triggers=False,
                config_dir=cfg,
            )
            fake_probe = {
                "gateway_url": "http://gw-a:8090",
                "uid": "admin",
                "groups": ["admin"],
                "vaults": [
                    {"remote_vault_id": "wiki", "name": "Wiki", "layout": "zh", "docs": 10, "sections": 100, "llm_egress": "allow"},
                    {"remote_vault_id": "market", "name": "Market", "layout": "zh", "docs": 20, "sections": 200, "llm_egress": "allow"},
                ],
            }
            state = console.ConsoleState(config_dir=cfg, client_home=home, enable_watcher=False)
            try:
                with mock.patch.object(console, "probe_remote_gateway", return_value=fake_probe):
                    state.connect_remote_gateway(
                        gateway_url="http://gw-a:8090",
                        token="tok_a",
                        selected_remote_ids=["market"],
                        sync_clients=True,
                    )
            finally:
                state.close()
            insp = {c["id"]: c for c in clients.inspect_all_clients(home=home)}["dsh"]["configured_servers"]
            self.assertEqual(sorted(insp.keys()), ["custom-other", "market", "wiki-remote"])
            self.assertEqual(insp["wiki-remote"]["mode"], "bridge")
            self.assertEqual(insp["market"]["mode"], "bridge")
            self.assertEqual(insp["custom-other"]["mode"], "bridge")


class TestP0IncrementalLayer2Index(unittest.TestCase):
    def test_incremental_add_modify_delete_exact_parity_and_hardlink(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "inc-l2"
            init_vault(v, name="IncL2", layout="zh")
            src_dir = v / "史料"
            for i in range(6):
                (src_dir / f"doc_{i}.md").write_text(
                    f"# 文档 {i}\n\n标准编号：GB/T 1000{i}-2020\n内容包含 1500V 直流开关柜与 35 kV 环网柜参数 {i * 11}。\n",
                    encoding="utf-8",
                )
            r0 = sync_vault(v)
            gen0 = r0["index"]["generation_id"]
            self.assertFalse(r0["index"].get("primary_incremental", False))

            # Verify JSONL hardlink dedup on POSIX
            if os.name == "posix":
                top_sec = v / "史料_md" / ".index" / "sections.jsonl"
                gen_sec = v / "史料_md" / ".index" / gen0 / "sections.jsonl"
                self.assertEqual(top_sec.stat().st_ino, gen_sec.stat().st_ino)

            # Mutate: ADD 1, MODIFY 1, DELETE 1
            (src_dir / "doc_new.md").write_text(
                "# 深圳17号线补充\n\n独特增量锚点 INC_ANCHOR_SZ17，参照 GB/T 10001-2020。\n",
                encoding="utf-8",
            )
            (src_dir / "doc_1.md").write_text(
                "# 文档 1 修订\n\n独特修改锚点 INC_MOD_DOC1，包含钢轨电位限制装置。\n",
                encoding="utf-8",
            )
            (src_dir / "doc_2.md").unlink()

            r_inc = sync_vault(v)
            idx_res = r_inc["index"]
            self.assertTrue(idx_res.get("primary_incremental"), idx_res)
            self.assertEqual(idx_res["docs"], 6)
            ok_inc, msgs_inc = check_index(v, deep=True)
            self.assertTrue(ok_inc, msgs_inc)

            inc_db = v / "史料_md" / ".index" / idx_res["generation_id"] / "bm25.sqlite"
            # Verify FTS5 integrity-check on incremental DB
            with closing(sqlite3.connect(str(inc_db))) as con:
                con.execute("INSERT INTO fts_units(fts_units) VALUES('integrity-check')")
                inc_meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
                inc_vocab = dict(con.execute("SELECT tok, df_sources FROM vocab").fetchall())
                inc_doc_meta = set(con.execute("SELECT source, title, fields_text FROM doc_meta").fetchall())
                inc_targets = sorted(con.execute("SELECT target_key, target_kind, target_source FROM doc_targets").fetchall())
                inc_links = sorted(con.execute("SELECT src_source, target_key, edge_type FROM doc_links").fetchall())

            # Compare with clean full rebuild
            r_full = rebuild_index(v, force=True)
            full_db = v / "史料_md" / ".index" / r_full["generation_id"] / "bm25.sqlite"
            with closing(sqlite3.connect(str(full_db))) as con:
                full_meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
                full_vocab = dict(con.execute("SELECT tok, df_sources FROM vocab").fetchall())
                full_doc_meta = set(con.execute("SELECT source, title, fields_text FROM doc_meta").fetchall())
                full_targets = sorted(con.execute("SELECT target_key, target_kind, target_source FROM doc_targets").fetchall())
                full_links = sorted(con.execute("SELECT src_source, target_key, edge_type FROM doc_links").fetchall())

            self.assertEqual(inc_meta["n_units"], full_meta["n_units"])
            self.assertEqual(inc_meta["n_sources"], full_meta["n_sources"])
            self.assertAlmostEqual(float(inc_meta["avg_len"]), float(full_meta["avg_len"]), places=4)
            self.assertEqual(inc_vocab, full_vocab)
            self.assertEqual(inc_doc_meta, full_doc_meta)
            self.assertEqual(inc_targets, full_targets)
            self.assertEqual(inc_links, full_links)

            # Verify search hits via BM25Index
            bm = BM25Index(v, backend="sqlite")
            try:
                self.assertEqual(bm.search("INC_ANCHOR_SZ17", k=3)[0]["source"], "史料/doc_new.md")
                self.assertEqual(bm.search("INC_MOD_DOC1", k=3)[0]["source"], "史料/doc_1.md")
                self.assertEqual(bm.search("10002", k=3), [])
            finally:
                bm.close()

    def test_corrupted_prev_db_and_dup_collision_fallback_to_full_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "inc-fallback"
            init_vault(v, name="IncFB", layout="zh")
            src_dir = v / "史料"
            (src_dir / "a.md").write_text("# A\n\nAlpha content 12345 unique.\n", encoding="utf-8")
            r0 = sync_vault(v)
            gen0 = r0["index"]["generation_id"]

            # 1. Corrupt previous bm25.sqlite -> must fall back cleanly
            (v / "史料_md" / ".index" / gen0 / "bm25.sqlite").write_bytes(b"BAD")
            (src_dir / "b.md").write_text("# B\n\nBeta content 67890 unique.\n", encoding="utf-8")
            r1 = sync_vault(v)
            self.assertFalse(r1["index"].get("primary_incremental", False))
            ok1, msgs1 = check_index(v, deep=True)
            self.assertTrue(ok1, msgs1)

            # 2. Duplicate hash collision -> must fall back cleanly to preserve dup folding
            (src_dir / "a_copy.md").write_text("# A\n\nAlpha content 12345 unique.\n", encoding="utf-8")
            r2 = sync_vault(v)
            self.assertFalse(r2["index"].get("primary_incremental", False))
            self.assertEqual(r2["index"]["duplicate_docs"], 1)
            ok2, msgs2 = check_index(v, deep=True)
            self.assertTrue(ok2, msgs2)


if __name__ == "__main__":
    unittest.main()
