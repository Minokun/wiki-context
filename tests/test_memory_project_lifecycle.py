"""Tests for 90-day project dormancy, deleted-dir detection, retrieval filtering, LRU decay, and CLI/MCP lifecycle."""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from wiki_context.cli import main as cli_main
from wiki_context.memory import (
    DEFAULT_PROJECT_DORMANT_DAYS,
    MemoryEngine,
    _parse_iso_utc,
    _recency_decay,
    _utc_now,
    project_dir_name,
    project_display_name,
    resolve_project_key,
    resolve_project_local_path,
)
from wiki_context.memory_dream import dream_memory
from wiki_context.memory_mcp import GlobalMemoryService
from wiki_context.time_utils import iso_shanghai


class TestMemoryProjectLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _age_project_and_note(
        self,
        eng: MemoryEngine,
        project_key: str,
        note_id: str,
        days_ago: int,
    ) -> None:
        old_iso = iso_shanghai(_utc_now() - dt.timedelta(days=days_ago))
        note = eng.get_note(note_id)
        assert note is not None
        raw = note.file_path.read_text(encoding="utf-8")
        lines = raw.splitlines()
        out_lines = []
        for ln in lines:
            if ln.startswith("created_at: "):
                out_lines.append(f'created_at: "{old_iso}"')
            elif ln.startswith("updated_at: "):
                out_lines.append(f'updated_at: "{old_iso}"')
            else:
                out_lines.append(ln)
        note.file_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

        meta_p = eng.root_dir / "projects" / project_dir_name(project_key) / "_project.json"
        if meta_p.is_file():
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
        else:
            meta = {"project": project_key, "display_name": project_display_name(project_key), "status": "active"}
        meta["last_active_at"] = old_iso
        meta["updated_at"] = old_iso
        meta_p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        eng.rebuild_index()

    def test_inactivity_90_days_auto_dormancy_and_default_filtering(self) -> None:
        eng = MemoryEngine(self.root / "mem", flat_layout=False)
        old_proj = "github.com/wxk/legacy-billing"
        new_proj = "github.com/wxk/active-gateway"

        n_old, _ = eng.save(
            "legacy-billing 队列服务监听 9091 端口并启用重试。",
            kind="fact",
            scope="project",
            project=old_proj,
            triggers=["队列端口", "billing端口"],
        )
        n_new, _ = eng.save(
            "active-gateway 服务监听 8080 端口并启用 TLS。",
            kind="fact",
            scope="project",
            project=new_proj,
            triggers=["网关端口"],
        )
        self._age_project_and_note(eng, old_proj, n_old.note_id, days_ago=DEFAULT_PROJECT_DORMANT_DAYS + 5)

        projs = {p["project"]: p for p in eng.list_projects()}
        self.assertEqual(projs[old_proj]["status"], "dormant")
        self.assertIn("90d", projs[old_proj]["reason"])
        self.assertEqual(projs[new_proj]["status"], "active")

        # Default scope="all" filters out dormant project
        hits_all = [n.note_id for n, _ in eng.recall("端口", scope="all")]
        self.assertIn(n_new.note_id, hits_all)
        self.assertNotIn(n_old.note_id, hits_all)

        # Default scope="auto" from active workspace also filters out dormant project
        hits_auto = [n.note_id for n, _ in eng.recall("端口", scope="auto", project=new_proj)]
        self.assertIn(n_new.note_id, hits_auto)
        self.assertNotIn(n_old.note_id, hits_auto)

    def test_deleted_directory_triggers_dormant_non_destructively_and_reactivates_on_save(self) -> None:
        eng = MemoryEngine(self.root / "mem_dir", flat_layout=False)
        repo_dir = self.root / "old-crm"
        (repo_dir / ".git").mkdir(parents=True)
        (repo_dir / ".git" / "config").write_text(
            '[core]\n\tbare = false\n[remote "origin"]\n\turl = git@github.com:wxk/old-crm.git\n',
            encoding="utf-8",
        )

        proj_key, _, _ = resolve_project_key(repo_dir)
        proj_path = resolve_project_local_path(repo_dir)
        self.assertEqual(proj_key, "github.com/wxk/old-crm")
        self.assertEqual(proj_path, str(repo_dir))

        note, _ = eng.save(
            "后台任务固定走 Celery Redis broker。",
            kind="fact",
            scope="project",
            project=proj_key,
            project_path=proj_path,
            triggers=["Celery配置"],
        )
        self.assertEqual(eng.get_project_status(proj_key)["status"], "active")

        # Simulate deleting the local repo directory on disk
        shutil.rmtree(repo_dir)
        st_after_rm = eng.get_project_status(proj_key)
        self.assertEqual(st_after_rm["status"], "dormant")
        self.assertEqual(st_after_rm["reason"], "paths_missing")
        self.assertTrue(note.file_path.is_file())  # Never physically deletes .md files

        # Filtered by default even though it's recent
        self.assertEqual(eng.recall("Celery", scope="all"), [])

        # Recreate repo and save a new note -> project reactivates automatically
        (repo_dir / ".git").mkdir(parents=True)
        eng.save("迁移到 Dramatiq worker。", kind="fact", scope="project", project=proj_key, project_path=str(repo_dir))
        self.assertEqual(eng.get_project_status(proj_key)["status"], "active")
        self.assertTrue(any(n.note_id == note.note_id for n, _ in eng.recall("Celery", scope="all")))

    def test_direct_user_mention_and_explicit_flags_unlock_dormant_only_when_asked(self) -> None:
        eng = MemoryEngine(self.root / "mem_unlock", flat_layout=False)
        crm_proj = "github.com/wxk/old-crm"
        cjk_proj = "local/弓网检测--deadbeef"
        generic_proj = "github.com/wxk/app"
        cur_proj = "github.com/wxk/wiki-context"

        n_crm, _ = eng.save(
            "开发服务固定使用 8081 端口。",
            kind="fact",
            scope="project",
            project=crm_proj,
            triggers=["开发端口"],
        )
        n_cjk, _ = eng.save(
            "标定相机采用 60fps 触发脉冲同步。",
            kind="fact",
            scope="project",
            project=cjk_proj,
            triggers=["相机标定"],
        )
        n_gen, _ = eng.save(
            "入口静态端口配置为 3001。",
            kind="fact",
            scope="project",
            project=generic_proj,
            triggers=["前端端口"],
        )
        self._age_project_and_note(eng, crm_proj, n_crm.note_id, days_ago=120)
        self._age_project_and_note(eng, cjk_proj, n_cjk.note_id, days_ago=120)
        self._age_project_and_note(eng, generic_proj, n_gen.note_id, days_ago=120)

        # 1. Indirect topic query in auto or all does NOT return dormant notes
        self.assertEqual(eng.recall("端口", scope="auto", project=cur_proj), [])
        self.assertEqual(eng.recall("端口", scope="all"), [])

        # 2. Direct mention of ASCII project name unlocks dormant project in auto & all
        hits_crm_auto = [n.note_id for n, _ in eng.recall("old-crm 的开发端口是什么", scope="auto", project=cur_proj)]
        self.assertIn(n_crm.note_id, hits_crm_auto)

        # 3. Direct project mention even without topic token overlap still retrieves project notes
        hits_crm_only = [n.note_id for n, _ in eng.recall("回忆一下 old-crm", scope="auto", project=cur_proj)]
        self.assertIn(n_crm.note_id, hits_crm_only)

        # 4. Direct mention of CJK project name unlocks it too
        hits_cjk = [n.note_id for n, _ in eng.recall("弓网检测的相机标定怎么配", scope="auto", project=cur_proj)]
        self.assertIn(n_cjk.note_id, hits_cjk)

        # 5. Generic short name like "app" must NOT unlock dormant project accidentally
        self.assertEqual(eng.recall("app 端口是什么", scope="auto", project=cur_proj), [])

        # 6. Explicit include_dormant=True or scope="project", project=crm_proj unlocks it
        self.assertIn(n_crm.note_id, [n.note_id for n, _ in eng.recall("端口", scope="all", include_dormant=True)])
        self.assertIn(n_crm.note_id, [n.note_id for n, _ in eng.recall("端口", scope="project", project=crm_proj)])

    def test_manual_archive_hides_until_history_and_can_reactivate(self) -> None:
        eng = MemoryEngine(self.root / "mem_arch", flat_layout=False)
        proj = "github.com/wxk/retired-svc"
        n_pinned, _ = eng.save(
            "retired-svc 部署前必须执行 db migrate。",
            kind="rule",
            scope="project",
            project=proj,
            pinned=True,
            triggers=["retired-svc发布"],
        )
        self.assertIn(n_pinned.note_id, eng.read_core_markdown())

        st = eng.archive_project(proj, reason="project retired")
        self.assertEqual(st["status"], "archived")
        self.assertNotIn(n_pinned.note_id, eng.read_core_markdown())

        # Hidden from regular recall, even with direct mention, scope=project, or include_dormant
        self.assertEqual(eng.recall("retired-svc", scope="auto"), [])
        self.assertEqual(eng.recall("retired-svc", scope="all", include_dormant=True), [])
        self.assertEqual(eng.recall("retired-svc", scope="project", project=proj), [])

        # Visible only with include_history=True
        hist_ids = [n.note_id for n, _ in eng.recall("retired-svc", scope="all", include_history=True)]
        self.assertIn(n_pinned.note_id, hist_ids)

        # Reversible via set_project_status("active")
        st2 = eng.set_project_status(proj, "active", reason="reopened")
        self.assertEqual(st2["status"], "active")
        self.assertIn(n_pinned.note_id, eng.read_core_markdown())
        self.assertIn(n_pinned.note_id, [n.note_id for n, _ in eng.recall("retired-svc", scope="project", project=proj)])

    def test_lru_decay_floor_min_score_and_pinned_immunity(self) -> None:
        now = _utc_now()
        old_iso = iso_shanghai(now - dt.timedelta(days=1500))
        # Fact/episode decay floors at 0.15; pinned/core stays 1.0
        self.assertAlmostEqual(_recency_decay("fact", old_iso, now), 0.15, places=4)
        self.assertAlmostEqual(_recency_decay("episode", old_iso, now), 0.15, places=4)
        self.assertAlmostEqual(_recency_decay("fact", old_iso, now, pinned=True), 1.0, places=4)
        self.assertAlmostEqual(_recency_decay("rule", old_iso, now), 1.0, places=4)

        eng = MemoryEngine(self.root / "mem_decay", flat_layout=False)
        n_ep, _ = eng.save("排查过一次 Redis 超时故障。", kind="episode", scope="global", author="cli")
        n_rule, _ = eng.save("所有缓存超时统一配置为 2 秒。", kind="rule", scope="global", pinned=True)
        # Age both notes to 1500 days
        old_ts = iso_shanghai(_utc_now() - dt.timedelta(days=1500))
        for note in (n_ep, n_rule):
            txt = note.file_path.read_text(encoding="utf-8")
            lines = [
                (f'updated_at: "{old_ts}"' if l.startswith("updated_at: ") else (f'created_at: "{old_ts}"' if l.startswith("created_at: ") else l))
                for l in txt.splitlines()
            ]
            note.file_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        eng.rebuild_index()

        # Default recall preserves strong pinned rule while weak stale episode scores far lower or drops
        hits_hi_min = eng.recall("超时", scope="global", min_score=0.2)
        hit_ids_hi = [n.note_id for n, _ in hits_hi_min]
        self.assertIn(n_rule.note_id, hit_ids_hi)
        self.assertNotIn(n_ep.note_id, hit_ids_hi)

        # record_access=True refreshes LRU anchor on hit
        hits_all = eng.recall("排查 超时 Redis 故障", scope="global", min_score=0.0, record_access=True)
        self.assertTrue(any(n.note_id == n_ep.note_id for n, _ in hits_all))
        reloaded = eng.get_note(n_ep.note_id)
        assert reloaded is not None
        self.assertTrue(reloaded.last_accessed_at)
        self.assertEqual(reloaded.access_count, 1)

    def test_lint_persists_dormant_and_dream_skips_inactive_projects(self) -> None:
        eng = MemoryEngine(self.root / "mem_dream", flat_layout=False)
        dormant_proj = "github.com/wxk/dormant-proj"
        active_proj = "github.com/wxk/live-proj"

        n_d, _ = eng.save("dormant-proj 使用旧版构建脚本。", kind="fact", scope="project", project=dormant_proj)
        n_a, _ = eng.save("live-proj 使用新版构建脚本。", kind="fact", scope="project", project=active_proj)
        self._age_project_and_note(eng, dormant_proj, n_d.note_id, days_ago=100)

        rep = eng.lint_memory()
        self.assertIn(dormant_proj, rep["projects"]["newly_dormant"])
        self.assertEqual(rep["projects"]["dormant_count"], 1)
        self.assertEqual(eng.get_project_status(dormant_proj)["stored_status"], "dormant")

        seen_buckets: list[str] = []

        def fake_llm(sys_p: str, usr_p: str) -> str:
            seen_buckets.append(usr_p)
            return json.dumps({"enrich": [], "merge": [], "conflicts": []})

        dream_rep = dream_memory(eng, llm_fn=fake_llm, dry_run=True)
        self.assertIn(dormant_proj, dream_rep["skipped_inactive_projects"])
        self.assertEqual(len(seen_buckets), 1)
        self.assertIn("live-proj", seen_buckets[0])

    def test_cli_mcp_and_readonly_safety(self) -> None:
        cfg_dir = self.root / "wctx_cfg"
        repo_dir = self.root / "alpha-service"
        (repo_dir / ".git").mkdir(parents=True)
        (repo_dir / ".git" / "config").write_text(
            '[remote "origin"]\n\turl = git@github.com:wxk/alpha-service.git\n',
            encoding="utf-8",
        )

        # CLI save records local path in _project.json
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main([
                "memory", "save", "-t", "alpha-service 使用 7070 端口。",
                "--kind", "fact", "--scope", "project", "--project", str(repo_dir),
                "--config-dir", str(cfg_dir),
            ])
        self.assertEqual(rc, 0)
        saved_id = json.loads(buf.getvalue())["memory"]["id"]

        svc = GlobalMemoryService(config_dir=cfg_dir)
        ctx = svc.tool_context({"project": str(repo_dir)})
        self.assertEqual(ctx["project"], "github.com/wxk/alpha-service")
        self.assertEqual(ctx["project_status"], "active")

        # Age project to dormant
        self._age_project_and_note(svc.engine, "github.com/wxk/alpha-service", saved_id, days_ago=95)
        ctx_d = svc.tool_context({})
        self.assertEqual(ctx_d["dormant_projects_count"], 1)

        # Verify read-only 0o444 SQLite safety on MCP tool_recall for both default and dormant unlock
        db_p = svc.engine._db_path
        svc.engine._cached_sig = ""
        os.chmod(db_p, 0o444)
        try:
            r_filtered = svc.tool_recall({"query": "端口", "scope": "all"})
            self.assertEqual(r_filtered["count"], 0)

            r_unlocked = svc.tool_recall({"query": "alpha-service 端口", "scope": "auto"})
            self.assertEqual(r_unlocked["count"], 1)
            self.assertEqual(r_unlocked["memories"][0]["project_status"], "dormant")
        finally:
            os.chmod(db_p, 0o644)

        # CLI recall --include-dormant
        buf_rec = io.StringIO()
        with contextlib.redirect_stdout(buf_rec):
            rc_rec = cli_main([
                "memory", "recall", "7070", "--scope", "all", "--include-dormant", "--config-dir", str(cfg_dir),
            ])
        self.assertEqual(rc_rec, 0)
        self.assertEqual(json.loads(buf_rec.getvalue())["count"], 1)

        # CLI projects archive & activate by display name
        buf_arch = io.StringIO()
        with contextlib.redirect_stdout(buf_arch):
            rc_arch = cli_main(["memory", "projects", "archive", "alpha-service", "--config-dir", str(cfg_dir)])
        self.assertEqual(rc_arch, 0)
        self.assertEqual(json.loads(buf_arch.getvalue())["status"], "archived")

        buf_act = io.StringIO()
        with contextlib.redirect_stdout(buf_act):
            rc_act = cli_main(["memory", "projects", "activate", "alpha-service", "--config-dir", str(cfg_dir)])
        self.assertEqual(rc_act, 0)
        self.assertEqual(json.loads(buf_act.getvalue())["status"], "active")


if __name__ == "__main__":
    unittest.main()
