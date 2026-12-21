"""Unit tests for nested freshness, compiler digest/egress guards, and DingTalk digest generation."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from wiki_context.compiler import (  # noqa: E402
    compile_vault,
    generate_domain_profile,
    is_digest_page,
    plan_compilation,
)
from wiki_context.dingtalk_digest import generate_dingtalk_digests  # noqa: E402
from wiki_context.freshness import (  # noqa: E402
    check_vault_freshness,
    parse_wiki_frontmatter,
    snapshot_wiki_hashes,
    split_frontmatter,
)
from wiki_context.indexer import rebuild_index  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


def _init_vault(root: Path, **cfg_extra) -> Path:
    (root / "sources").mkdir(parents=True, exist_ok=True)
    (root / "mirrors").mkdir(parents=True, exist_ok=True)
    (root / "wiki").mkdir(parents=True, exist_ok=True)
    cfg = {"name": root.name, "layout": "en", **cfg_extra}
    (root / "vault.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return root


def _seed_wal_messages(vault: Path, rows: list[tuple]) -> Path:
    wal = vault / ".dingtalk_wal.sqlite"
    conn = sqlite3.connect(str(wal))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS conversations (
            conversation_id TEXT PRIMARY KEY,
            name TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS messages (
            conversation_id TEXT NOT NULL,
            msg_id TEXT NOT NULL,
            shard_rel TEXT NOT NULL,
            section_key TEXT NOT NULL,
            edit_version INTEGER DEFAULT 0,
            recalled INTEGER DEFAULT 0,
            content_hash TEXT DEFAULT '',
            sent_ms INTEGER NOT NULL,
            sender TEXT NOT NULL,
            body TEXT NOT NULL,
            reply_quote TEXT DEFAULT '',
            PRIMARY KEY (conversation_id, msg_id)
        )
        """
    )
    conn.execute("INSERT OR REPLACE INTO conversations VALUES ('cid1234', '研发联调群')")
    conn.executemany(
        "INSERT INTO messages (conversation_id, msg_id, shard_rel, section_key, recalled, sent_ms, sender, body) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()
    return wal


class TestFreshnessAndCompilerGuards(unittest.TestCase):
    def test_freshness_rglob_nested_symlinks_and_safe_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            outside = Path(td) / "outside.md"
            outside.write_text("---\ntitle: secret\n---\nsecret\n", encoding="utf-8")

            vdir = _init_vault(Path(td) / "vault")
            src = vdir / "sources" / "groups" / "dev" / "2026-12" / "2026-12-21_dev_p01.md"
            src.parent.mkdir(parents=True, exist_ok=True)
            src.write_text("# 2026-12-21 研发群\n\n初始讨论内容。\n", encoding="utf-8")
            sync_vault(vdir)
            rebuild_index(vdir)

            nested = vdir / "wiki" / "digests" / "groups" / "dev" / "2026-W52.md"
            nested.parent.mkdir(parents=True, exist_ok=True)
            nested.write_text(
                "---\n"
                "title: 2026-W52 dev digest\n"
                "type: digest\n"
                "status: draft\n"
                "sources:\n"
                '  - "sources/groups/dev/2026-12/2026-12-21_dev_p01.md"\n'
                "---\n\n# 2026-W52 dev digest\n",
                encoding="utf-8",
            )
            # Hidden file and symlink escaping wiki_root must be ignored
            hidden = vdir / "wiki" / ".hidden" / "skip.md"
            hidden.parent.mkdir(parents=True, exist_ok=True)
            hidden.write_text("---\nsources:\n  - sources/groups/dev/2026-12/2026-12-21_dev_p01.md\n---\n", encoding="utf-8")
            try:
                (vdir / "wiki" / "escape_link.md").symlink_to(outside)
            except OSError:
                pass

            updated = snapshot_wiki_hashes(vdir, page="digests/groups/dev/2026-W52.md")
            self.assertEqual(updated, ["digests/groups/dev/2026-W52.md"])
            self.assertEqual(snapshot_wiki_hashes(vdir, page="../outside.md"), [])
            self.assertEqual(snapshot_wiki_hashes(vdir, page=str(outside)), [])

            fresh = check_vault_freshness(vdir)
            pages = {r["page"]: r for r in fresh}
            self.assertEqual(list(pages.keys()), ["digests/groups/dev/2026-W52.md"])
            self.assertEqual(pages["digests/groups/dev/2026-W52.md"]["state"], "fresh")
            self.assertEqual(pages["digests/groups/dev/2026-W52.md"]["source"], "wiki/digests/groups/dev/2026-W52.md")

            # Mutate source -> nested digest becomes stale
            src.write_text("# 2026-12-21 研发群\n\n更新后的讨论内容。\n", encoding="utf-8")
            sync_vault(vdir)
            rebuild_index(vdir)
            stale = check_vault_freshness(vdir, only_stale=True)
            self.assertEqual([r["page"] for r in stale], ["digests/groups/dev/2026-W52.md"])
            self.assertEqual(stale[0]["state"], "stale")

    def test_compiler_guards_digest_epoch_and_llm_egress(self) -> None:
        self.assertTrue(is_digest_page("digests/groups/dev/2026-W52.md"))
        self.assertTrue(is_digest_page("wiki/digests/minutes/2026-12.md"))
        self.assertTrue(is_digest_page("知识库/digests/minutes/2026-12.md"))
        self.assertFalse(is_digest_page("architecture.md"))

        with tempfile.TemporaryDirectory() as td:
            vdir = _init_vault(Path(td) / "vault", redaction_epoch=2)
            src = vdir / "sources" / "spec.md"
            src.write_text("# Spec\n\nVersion 2.0 details.\n", encoding="utf-8")
            sync_vault(vdir)
            rebuild_index(vdir)
            src_hash = hashlib.sha256(src.read_bytes()).hexdigest()

            # Digest page citing stale source must NOT appear in plan_compilation stale_pages
            digest_p = vdir / "wiki" / "digests" / "minutes" / "2026-12.md"
            digest_p.parent.mkdir(parents=True, exist_ok=True)
            digest_p.write_text(
                "---\n"
                "title: digest\n"
                "type: digest\n"
                "status: draft\n"
                "sources:\n"
                '  - "sources/spec.md"\n'
                "source_hashes:\n"
                '  "sources/spec.md": "deadbeef"\n'
                "---\n\n# digest\n",
                encoding="utf-8",
            )
            # Non-digest nested page with fresh hash BUT redacted_epoch=1 < cfg.redaction_epoch=2 MUST be invalidated
            reg_p = vdir / "wiki" / "guides" / "spec_guide.md"
            reg_p.parent.mkdir(parents=True, exist_ok=True)
            reg_p.write_text(
                "---\n"
                "title: spec guide\n"
                "type: guide\n"
                "status: draft\n"
                "redacted_epoch: 1\n"
                "sources:\n"
                '  - "sources/spec.md"\n'
                "source_hashes:\n"
                f'  "sources/spec.md": "{src_hash}"\n'
                "---\n\n# spec guide\n",
                encoding="utf-8",
            )
            plan = plan_compilation(vdir)
            self.assertNotIn("digests/minutes/2026-12.md", plan["stale_pages"])
            self.assertIn("digests/minutes/2026-12.md", plan["skipped_digest_pages"])
            self.assertIn("guides/spec_guide.md", plan["stale_pages"])
            self.assertEqual(plan["uncompiled_sources"], [])

            # only_local blocks empty base_url in compile_vault and generate_domain_profile
            v_ol = _init_vault(Path(td) / "v_ol", sensitive=False, llm_egress="only_local")
            (v_ol / "sources" / "doc.md").write_text("# Doc\n\nLocal only content.\n", encoding="utf-8")
            sync_vault(v_ol)
            rebuild_index(v_ol)
            with self.assertRaises(PermissionError):
                compile_vault(v_ol, base_url="", llm_fn=None)
            with self.assertRaises(PermissionError):
                generate_domain_profile(v_ol, llm_cfg={"base_url": ""}, caller=None, force=True)

            # forbid blocks even custom llm_fn / caller
            v_fb = _init_vault(Path(td) / "v_fb", sensitive=False, llm_egress="forbid")
            (v_fb / "sources" / "doc.md").write_text("# Doc\n\nForbidden content.\n", encoding="utf-8")
            sync_vault(v_fb)
            rebuild_index(v_fb)
            with self.assertRaises(PermissionError):
                compile_vault(v_fb, base_url="http://127.0.0.1:11434/v1", llm_fn=lambda s, u: "nope")
            with self.assertRaises(PermissionError):
                generate_domain_profile(
                    v_fb,
                    llm_cfg={"base_url": "http://127.0.0.1:11434/v1"},
                    caller=lambda s, u: "{}",
                    force=True,
                )


class TestDingTalkDigestGenerator(unittest.TestCase):
    def test_generates_isolated_group_and_minutes_digests_and_wal_anchors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vdir = _init_vault(Path(td) / "vault")
            grp_shard = vdir / "sources" / "groups" / "dev-sync" / "2026-12" / "2026-12-21_dev-sync_p01.md"
            grp_shard.parent.mkdir(parents=True, exist_ok=True)
            grp_orig = "# 2026-12-21 研发联调群 讨论归档 (p01)\n\n原始分片。\n"
            grp_shard.write_text(grp_orig, encoding="utf-8")

            min_file = vdir / "sources" / "minutes" / "2026-12" / "2026-12-20_周会__abcd1234.md"
            min_file.parent.mkdir(parents=True, exist_ok=True)
            min_orig = "---\nsource_type: dingtalk_minutes\ntask_uuid: \"abcd1234\"\nsource_mtime: \"2026-12-20T10:00:00+08:00\"\n---\n\n# 2026-12-20 周会 会议纪要\n\n确定 v0.9.0 发布窗口为 2026-12-30。\n"
            min_file.write_text(min_orig, encoding="utf-8")

            base_dt = datetime(2026, 12, 21, 9, 0, tzinfo=timezone(timedelta(hours=8)))
            base_ms = int(base_dt.timestamp() * 1000)
            shard_rel = "groups/dev-sync/2026-12/2026-12-21_dev-sync_p01.md"
            wal_rows = [
                ("cid1234", "m1", shard_rel, "09:00-10:00", 0, base_ms, "张三", "v0.9.0 接口联调今天开始"),
                ("cid1234", "m2", shard_rel, "09:00-10:00", 0, base_ms + 60_000, "李四", "收到"),
                ("cid1234", "m3", shard_rel, "09:00-10:00", 0, base_ms + 120_000, "李四", "ok"),
                ("cid1234", "m4", shard_rel, "09:00-10:00", 1, base_ms + 180_000, "王五", "这条已经撤回不能进摘要"),
                ("cid1234", "m5", shard_rel, "09:00-10:00", 0, base_ms + 240_000, "张三", "@all 请在 17:00 前提交测试报告"),
                ("cid1234", "m6", shard_rel, "09:00-10:00", 0, base_ms + 300_000, "李四", "网关 403 隐私拦截测试已经全部通过"),
                ("cid1234", "m7", shard_rel, "09:00-10:00", 0, base_ms + 360_000, "赵六", "压力测试 P99 延迟 18ms 达标"),
                ("cid1234", "m8", shard_rel, "09:00-10:00", 0, base_ms + 420_000, "王五", "部署脚本已完成回滚验证"),
            ]
            wal_path = _seed_wal_messages(vdir, wal_rows)

            prompts_seen: list[dict] = []

            def _fake_llm(sys_p: str, user_p: str) -> str:
                del sys_p
                payload = json.loads(user_p)
                prompts_seen.append(payload)
                return "## 关键结论\n\n<!-- must strip this html comment -->\n- 确认发布版本 v0.9.0，压测 P99 为 18ms。\n"

            # Dry run makes zero writes and zero LLM calls
            dry = generate_dingtalk_digests(vdir, llm_fn=_fake_llm, dry_run=True)
            self.assertTrue(dry["dry_run"])
            self.assertEqual(len(prompts_seen), 0)
            self.assertEqual(len(dry["planned_pages"]), 2)

            res = generate_dingtalk_digests(vdir, llm_fn=_fake_llm, period="weekly", min_messages=5)
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["generated_pages"]), 2)
            self.assertTrue(any(p.startswith("digests/groups/dev-sync/") for p in res["generated_pages"]))
            self.assertIn("digests/minutes/2026-12.md", res["generated_pages"])

            # Verify noise filter kept @all and dropped acks/recalled
            grp_prompt = next(p for p in prompts_seen if p["type"] == "dingtalk_group_digest")
            bodies = [m["body"] for m in grp_prompt["messages"]]
            self.assertEqual(len(bodies), 5)
            self.assertTrue(any("@all" in b for b in bodies))
            self.assertNotIn("收到", bodies)
            self.assertNotIn("ok", bodies)
            self.assertFalse(any("撤回" in b for b in bodies))

            # Verify sources untouched
            self.assertEqual(grp_shard.read_text(encoding="utf-8"), grp_orig)
            self.assertEqual(min_file.read_text(encoding="utf-8"), min_orig)

            # Verify generated Markdown invariants
            for rel in res["generated_pages"]:
                txt = (vdir / "wiki" / rel).read_text(encoding="utf-8")
                self.assertNotIn("<!--", txt)
                fm, body = split_frontmatter(txt)
                meta = parse_wiki_frontmatter(fm)
                self.assertEqual(meta["type"], "digest")
                self.assertEqual(meta["status"], "draft")
                self.assertTrue(meta["sources"])
                self.assertTrue(meta["source_hashes"])
                self.assertIn("digest_period:", fm)
                self.assertIn("digest_version: 1", fm)
                self.assertIn("redacted_epoch: 0", fm)
                self.assertTrue(body.lstrip().startswith("# "))

            # Verify digest_runs rows with structured source_anchors
            conn = sqlite3.connect(str(wal_path))
            run_rows = conn.execute("SELECT digest_rel, scope_type, source_anchors_json FROM digest_runs").fetchall()
            conn.close()
            self.assertEqual(len(run_rows), 2)
            by_type = {r[1]: json.loads(r[2]) for r in run_rows}
            self.assertEqual(len(by_type["group"]), 5)
            self.assertIn("msg_id", by_type["group"][0])
            self.assertEqual(by_type["minutes"][0]["task_uuid"], "abcd1234")

            # Mark minutes digest reviewed -> re-run skips it!
            min_digest = vdir / "wiki" / "digests" / "minutes" / "2026-12.md"
            reviewed_txt = min_digest.read_text(encoding="utf-8").replace("status: draft", "status: reviewed", 1)
            min_digest.write_text(reviewed_txt, encoding="utf-8")
            res2 = generate_dingtalk_digests(vdir, llm_fn=_fake_llm, period="weekly", min_messages=5)
            self.assertIn("digests/minutes/2026-12.md", res2["skipped_reviewed_pages"])
            self.assertEqual(min_digest.read_text(encoding="utf-8"), reviewed_txt)

    def test_redaction_state_epoch_abort_and_egress_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v_pend = _init_vault(Path(td) / "pend", redaction_state="pending")
            with self.assertRaises(PermissionError):
                generate_dingtalk_digests(v_pend, llm_fn=lambda s, u: "## ok")

            v_forbid = _init_vault(Path(td) / "fb", llm_egress="forbid")
            with self.assertRaises(PermissionError):
                generate_dingtalk_digests(
                    v_forbid, base_url="http://127.0.0.1:11434/v1", llm_fn=lambda s, u: "## ok"
                )

            v_ol = _init_vault(Path(td) / "ol", llm_egress="only_local")
            with self.assertRaises(PermissionError):
                generate_dingtalk_digests(v_ol, base_url="https://api.openai.com/v1", llm_fn=lambda s, u: "## ok")

            # Mid-run redaction_epoch bump aborts before writing
            v_race = _init_vault(Path(td) / "race", redaction_epoch=0, redaction_state="idle")
            min_file = v_race / "sources" / "minutes" / "2026-12" / "2026-12-20_race__11112222.md"
            min_file.parent.mkdir(parents=True, exist_ok=True)
            min_file.write_text("# 2026-12-20 race\n\n内容。\n", encoding="utf-8")

            def _bump_epoch(sys_p: str, user_p: str) -> str:
                del sys_p, user_p
                (v_race / "vault.json").write_text(
                    json.dumps({"name": "race", "layout": "en", "redaction_epoch": 1, "redaction_state": "idle"}),
                    encoding="utf-8",
                )
                return "## 摘要\n\n明文内容。"

            with self.assertRaises(PermissionError):
                generate_dingtalk_digests(v_race, llm_fn=_bump_epoch)
            self.assertFalse((v_race / "wiki" / "digests" / "minutes" / "2026-12.md").exists())

    def test_min_messages_and_sources_fallback_without_wal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vdir = _init_vault(Path(td) / "fb_vault")
            grp_shard = vdir / "sources" / "groups" / "ops" / "2026-12" / "2026-12-21_ops_p01.md"
            grp_shard.parent.mkdir(parents=True, exist_ok=True)
            grp_shard.write_text(
                "# 2026-12-21 ops\n\n"
                "- 告警恢复完成\n"
                "- 数据库连接池调至 64\n"
                "- 收到\n",
                encoding="utf-8",
            )
            res_skip = generate_dingtalk_digests(
                vdir, llm_fn=lambda s, u: "## 要点\n\nOK", min_messages=5
            )
            self.assertEqual(res_skip["generated_pages"], [])
            self.assertEqual(len(res_skip["skipped_groups"]), 1)

            res_ok = generate_dingtalk_digests(
                vdir, llm_fn=lambda s, u: "## 要点\n\n连接池调至 64。", min_messages=2
            )
            self.assertEqual(len(res_ok["generated_pages"]), 1)
            wal_path = vdir / ".dingtalk_wal.sqlite"
            self.assertTrue(wal_path.is_file())
            if os.name != "nt":
                self.assertEqual(wal_path.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
