"""Unit and integration tests for DingTalk connector scheduled incremental sync."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.config import VaultConfig  # noqa: E402
from wiki_context.console import (  # noqa: E402
    DINGTALK_AUTO_SYNC_INTERVALS,
    DINGTALK_SYNC_SOURCE_TYPES,
    READONLY_SYNC_SOURCE_TYPES,
    ConflictError,
    ConsoleState,
    compute_due_dingtalk_vaults,
    create_console_server,
    normalize_dingtalk_sync_interval,
)
from wiki_context.dingtalk_chat_sync import _open_wal_db, WAL_DB_FILENAME  # noqa: E402
from wiki_context.dws_client import DwsError, _write_auth_state_unlocked, read_auth_state  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402


def _iso_ago(seconds: float) -> str:
    ts = datetime.now(timezone(timedelta(hours=8))) - timedelta(seconds=seconds)
    return ts.isoformat(timespec="seconds")


class TestDingTalkScheduleHelpers(unittest.TestCase):
    def test_normalize_interval_presets_and_validation(self) -> None:
        for key in ("off", "1h", "1d", "1w", "1m"):
            self.assertEqual(normalize_dingtalk_sync_interval(key, strict=True), key)
            self.assertEqual(normalize_dingtalk_sync_interval(f" {key.upper()} ", strict=True), key)

        self.assertEqual(normalize_dingtalk_sync_interval(""), "1d")
        self.assertEqual(normalize_dingtalk_sync_interval("invalid"), "1d")
        for bad in ("", "5m", "2d", "forever"):
            with self.assertRaises(ValueError):
                normalize_dingtalk_sync_interval(bad, strict=True)

        self.assertEqual(DINGTALK_AUTO_SYNC_INTERVALS["1h"], 3600)
        self.assertEqual(DINGTALK_AUTO_SYNC_INTERVALS["1d"], 86400)
        self.assertEqual(DINGTALK_AUTO_SYNC_INTERVALS["1w"], 7 * 86400)
        self.assertEqual(DINGTALK_AUTO_SYNC_INTERVALS["1m"], 30 * 86400)

    def test_compute_due_vaults_ordering_backoff_and_filtering(self) -> None:
        now_ts = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone(timedelta(hours=8))).timestamp()

        def iso_offset(delta_sec: float) -> str:
            return datetime.fromtimestamp(now_ts + delta_sec, tz=timezone(timedelta(hours=8))).isoformat(timespec="seconds")

        vaults = [
            {"id": "local-normal", "source_type": "local", "dingtalk_last_synced_at": ""},
            {"id": "remote-kb", "kind": "remote", "source_type": "dingtalk_wiki", "dingtalk_last_synced_at": ""},
            {"id": "dt-never", "source_type": "dingtalk_wiki", "dingtalk_last_synced_at": ""},
            {"id": "dt-old", "source_type": "dingtalk_wiki", "dingtalk_last_synced_at": iso_offset(-26 * 3600)},
            {"id": "dt-fresh", "source_type": "dingtalk_minutes", "dingtalk_last_synced_at": iso_offset(-2 * 3600)},
            {"id": "dt-backoff", "source_type": "dingtalk_wiki", "dingtalk_last_synced_at": iso_offset(-40 * 3600)},
        ]
        # Remote vault has source_type set only hypothetically; let's omit it from real cases:
        vaults = [v for v in vaults if v["id"] != "remote-kb"]

        due, earliest = compute_due_dingtalk_vaults(
            vaults,
            interval="1d",
            now_ts=now_ts,
            backoff_until_map={"dt-backoff": now_ts + 900},
        )
        self.assertEqual([v["id"] for v in due], ["dt-never", "dt-old"])
        self.assertEqual(earliest, now_ts - 2 * 3600)

        due_off, earliest_off = compute_due_dingtalk_vaults(vaults, interval="off", now_ts=now_ts)
        self.assertEqual(due_off, [])
        self.assertIsNone(earliest_off)

        due_1h, _ = compute_due_dingtalk_vaults(
            vaults,
            interval="1h",
            now_ts=now_ts,
            backoff_until_map={"dt-backoff": now_ts + 900},
        )
        self.assertEqual([v["id"] for v in due_1h], ["dt-never", "dt-old", "dt-fresh"])

        due_1w, _ = compute_due_dingtalk_vaults(vaults, interval="1w", now_ts=now_ts)
        self.assertEqual([v["id"] for v in due_1w], ["dt-never"])

        due_1m, _ = compute_due_dingtalk_vaults(vaults, interval="1m", now_ts=now_ts)
        self.assertEqual([v["id"] for v in due_1m], ["dt-never"])

        self.assertIn("dingtalk_chat", DINGTALK_SYNC_SOURCE_TYPES)
        self.assertIn("dingtalk_chat", READONLY_SYNC_SOURCE_TYPES)
        chat_due, _ = compute_due_dingtalk_vaults(
            [{"id": "dt-chat-1", "source_type": "dingtalk_chat", "dingtalk_last_synced_at": ""}],
            interval="1d",
            now_ts=now_ts,
        )
        self.assertEqual([v["id"] for v in chat_due], ["dt-chat-1"])

    def test_unwrap_dws_list_fail_closed(self) -> None:
        self.assertEqual(ConsoleState._unwrap_dws_list([{"id": "1"}], ("items",)), ([{"id": "1"}], False))
        self.assertEqual(ConsoleState._unwrap_dws_list({"items": [{"id": "1"}]}, ("items",)), ([{"id": "1"}], False))
        self.assertEqual(
            ConsoleState._unwrap_dws_list(
                {"data": {"items": [{"id": "1"}], "complete": True, "meta": {"pagination": {"nextCursor": "c2"}}}},
                ("items",),
            ),
            ([{"id": "1"}], False),
        )
        self.assertEqual(
            ConsoleState._unwrap_dws_list(
                {"data": {"items": [{"id": "1"}], "autoPageComplete": True}},
                ("items",),
            ),
            ([{"id": "1"}], True),
        )


class TestDingTalkSchedulerIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg_dir = self.root / "wctx-home"
        self.state = ConsoleState(
            config_dir=self.cfg_dir,
            enable_watcher=True,
            dingtalk_sched_tick_sec=60.0,
            dingtalk_sched_startup_delay_sec=300.0,
        )
        self.v1 = self.root / "dt-v1"
        self.v2 = self.root / "dt-v2"
        self.v3 = self.root / "dt-v3"
        for vp, name in ((self.v1, "研发库"), (self.v2, "财务库"), (self.v3, "听记库")):
            init_vault(vp, layout="zh", name=name)

        def _seed(tx):
            tx.console["dingtalk"] = {
                "active_profile": "prof-1",
                "corp_name": "测试组织",
                "auto_sync_interval": "1d",
            }
            tx.console["vaults"] = [
                {
                    "id": "dt-v1",
                    "kind": "local",
                    "source_type": "dingtalk_wiki",
                    "dingtalk_profile": "prof-1",
                    "dingtalk_target_id": "ws-1",
                    "dingtalk_last_synced_at": _iso_ago(28 * 3600),
                    "storage_mode": "managed",
                    "name": "研发库",
                    "layout": "zh",
                    "path": str(self.v1),
                },
                {
                    "id": "dt-v2",
                    "kind": "local",
                    "source_type": "dingtalk_wiki",
                    "dingtalk_profile": "prof-1",
                    "dingtalk_target_id": "ws-2",
                    "dingtalk_last_synced_at": _iso_ago(26 * 3600),
                    "storage_mode": "managed",
                    "name": "财务库",
                    "layout": "zh",
                    "path": str(self.v2),
                },
                {
                    "id": "dt-v3",
                    "kind": "local",
                    "source_type": "dingtalk_minutes",
                    "dingtalk_profile": "prof-1",
                    "dingtalk_target_id": "all:days-30",
                    "dingtalk_last_synced_at": _iso_ago(3600),
                    "storage_mode": "managed",
                    "name": "听记库",
                    "layout": "zh",
                    "path": str(self.v3),
                },
            ]

        self.state._mutate_state(_seed)

    def tearDown(self) -> None:
        self.state.close()
        self._tmp.cleanup()

    def test_sequential_sweep_skips_active_and_aborts_on_auth_error(self) -> None:
        active_now = 0
        max_concurrent = 0
        order: list[str] = []
        lock = threading.Lock()

        def fake_sync(vid: str, *, force: bool = False):
            nonlocal active_now, max_concurrent
            with lock:
                active_now += 1
                max_concurrent = max(max_concurrent, active_now)
                order.append(vid)
            time.sleep(0.05)
            with lock:
                active_now -= 1
            self.state._update_dingtalk_vault_sync_ts(vid, _iso_ago(0))
            return {"vault_id": vid, "converted": 0, "pruned": 0, "index": {"noop": True}}

        with (
            mock.patch.object(self.state.dws_bin, "detect", return_value={"installed": True, "version": "1.0.0", "bin_path": "/bin/dws"}),
            mock.patch.object(self.state, "sync_registered_vault", side_effect=fake_sync),
        ):
            # Mark dt-v2 as already running manually so scheduler skips it
            self.state._active_sync_jobs["dt-v2"] = "manual-job"
            res = self.state.run_dingtalk_scheduled_sweep(inter_vault_delay_sec=0.0, poll_interval_sec=0.02)
            self.state._active_sync_jobs.pop("dt-v2", None)

            self.assertTrue(res["ran"])
            self.assertEqual(res["synced"], 1)
            self.assertEqual(res["skipped"], 1)
            self.assertEqual(order, ["dt-v1"])
            self.assertEqual(max_concurrent, 1)

            # Force-all runs sequentially across all 3 vaults
            order.clear()
            res_all = self.state.run_dingtalk_scheduled_sweep(
                force_all=True,
                inter_vault_delay_sec=0.0,
                poll_interval_sec=0.02,
            )
            self.assertTrue(res_all["ran"])
            self.assertEqual(res_all["synced"], 3)
            self.assertEqual(max_concurrent, 1)
            self.assertEqual(set(order), {"dt-v1", "dt-v2", "dt-v3"})

        # Structured auth failure aborts remaining vaults early and persists AUTH_REQUIRED circuit breaker
        auth_calls: list[str] = []

        def fake_auth_fail(vid: str, *, force: bool = False):
            auth_calls.append(vid)
            raise DwsError("DingTalk auth token expired (401)", category="auth", reason="auth_expired")

        with (
            mock.patch.object(self.state.dws_bin, "detect", return_value={"installed": True, "version": "1.0.0", "bin_path": "/bin/dws"}),
            mock.patch.object(self.state, "sync_registered_vault", side_effect=fake_auth_fail),
        ):
            res_fail = self.state.run_dingtalk_scheduled_sweep(
                force_all=True,
                inter_vault_delay_sec=0.0,
                poll_interval_sec=0.02,
            )
            self.assertTrue(res_fail["ran"])
            self.assertEqual(res_fail["failed"], 1)
            self.assertTrue(res_fail["auth_required"])
            self.assertEqual(len(auth_calls), 1)
            self.assertIn("401", self.state._get_dingtalk_config().get("auto_sync_last_error", ""))
            self.assertTrue(self.state._get_dingtalk_config().get("auto_sync_auth_required"))

            # Subsequent non-forced sweep is circuit-broken until auth recovers
            blocked = self.state.run_dingtalk_scheduled_sweep(inter_vault_delay_sec=0.0)
            self.assertFalse(blocked["ran"])
            self.assertEqual(blocked["reason"], "auth_required")

    def test_substring_401_does_not_trip_auth_breaker(self) -> None:
        calls: list[str] = []

        def fake_non_auth_err(vid: str, *, force: bool = False):
            calls.append(vid)
            raise RuntimeError("token count mismatch 401")

        with (
            mock.patch.object(self.state.dws_bin, "detect", return_value={"installed": True, "version": "1.0.0", "bin_path": "/bin/dws"}),
            mock.patch.object(self.state, "sync_registered_vault", side_effect=fake_non_auth_err),
        ):
            res = self.state.run_dingtalk_scheduled_sweep(
                force_all=True,
                inter_vault_delay_sec=0.0,
                poll_interval_sec=0.02,
            )
            self.assertEqual(len(calls), 3)
            self.assertEqual(res["failed"], 3)
            self.assertFalse(res["auth_required"])
            self.assertFalse(self.state._get_dingtalk_config().get("auto_sync_auth_required", False))

    def test_finish_now_backoff_and_partial_states(self) -> None:
        old_ts_v1 = self.state._get_dingtalk_config()
        self.assertIsInstance(old_ts_v1, dict)

        def _get_vault_ts(vid: str) -> tuple[str, str]:
            rec = self.state.get_vault_record(vid)
            return str(rec.get("dingtalk_last_synced_at") or ""), str(rec.get("dingtalk_last_partial_at") or "")

        orig_v1_synced, _ = _get_vault_ts("dt-v1")
        orig_v2_synced, _ = _get_vault_ts("dt-v2")

        def fake_partial(vid: str, *, force: bool = False):
            if vid == "dt-v1":
                time.sleep(0.15)
                rep = {
                    "ok": False,
                    "status": "PARTIAL_SAVED",
                    "synced_at": _iso_ago(0),
                    "errors": [{"error": "transient timeout", "category": "api", "retryable": True}],
                }
                self.state._update_dingtalk_vault_sync_meta(vid, synced_at=rep["synced_at"], dt_status="PARTIAL_SAVED")
                return {"vault_id": vid, "dingtalk_sync": rep, "index": {"noop": True}}
            if vid == "dt-v2":
                time.sleep(0.15)
                return {
                    "vault_id": vid,
                    "dingtalk_sync": {
                        "ok": False,
                        "status": "PARTIAL_STALE",
                        "synced_at": _iso_ago(0),
                        "errors": [{"error": "incomplete page", "category": "api", "retryable": True}],
                    },
                    "index": {"noop": True},
                }
            return {
                "vault_id": vid,
                "dingtalk_sync": {"ok": True, "status": "SUCCEEDED", "synced_at": _iso_ago(0)},
                "index": {"noop": True},
            }

        start_wall = time.time()
        with (
            mock.patch.object(self.state.dws_bin, "detect", return_value={"installed": True, "version": "1.0.0", "bin_path": "/bin/dws"}),
            mock.patch.object(self.state, "sync_registered_vault", side_effect=fake_partial),
            mock.patch.object(self.state, "maybe_auto_generate_domain_profile_async") as mock_prof,
            mock.patch("wiki_context.console.random.uniform", return_value=1.0),
        ):
            self.state._update_dingtalk_config({"auto_sync_interval": "1h"})
            # Set dt-v3 to ready so profile gate is exercised
            self.state.save_llm_compiler_config({
                "mode": "custom",
                "base_url": "http://127.0.0.1:11434/v1",
                "model": "mock",
                "api_key": "k",
                "auto_compile_on_sync": False,
            })
            mock_prof.reset_mock()
            res = self.state.run_dingtalk_scheduled_sweep(
                force_all=True,
                inter_vault_delay_sec=0.0,
                poll_interval_sec=0.02,
            )
            self.assertEqual(res["synced"], 1)
            self.assertEqual(res["partial"], 2)
            # PARTIAL_SAVED & SUCCEEDED may trigger profile async, PARTIAL_STALE must NOT
            prof_vids = [c.args[0] for c in mock_prof.call_args_list]
            self.assertIn("dt-v1", prof_vids)
            self.assertIn("dt-v3", prof_vids)
            self.assertNotIn("dt-v2", prof_vids)

        v1_synced, v1_partial = _get_vault_ts("dt-v1")
        v2_synced, v2_partial = _get_vault_ts("dt-v2")
        self.assertEqual(v1_synced, orig_v1_synced)
        self.assertTrue(bool(v1_partial))
        self.assertEqual(v2_synced, orig_v2_synced)
        self.assertEqual(v2_partial, "")
        self.assertGreaterEqual(self.state._dt_sched_backoff_until["dt-v1"], start_wall + 3600.0 + 0.1)
        self.assertGreaterEqual(self.state._dt_sched_backoff_until["dt-v2"], start_wall + 300.0 + 0.1)
        self.assertEqual(self.state._dt_sched_fail_streak.get("dt-v1"), 1)
        self.assertEqual(self.state._dt_sched_fail_streak.get("dt-v2"), 1)
        self.assertNotIn("dt-v3", self.state._dt_sched_fail_streak)

        # Second PARTIAL_STALE doubles backoff to 600s
        with (
            mock.patch.object(self.state.dws_bin, "detect", return_value={"installed": True, "version": "1.0.0", "bin_path": "/bin/dws"}),
            mock.patch.object(self.state, "sync_registered_vault", side_effect=fake_partial),
            mock.patch("wiki_context.console.random.uniform", return_value=1.0),
        ):
            before_2 = time.time()
            self.state.run_dingtalk_scheduled_sweep(
                force_all=True,
                inter_vault_delay_sec=0.0,
                poll_interval_sec=0.02,
            )
        self.assertEqual(self.state._dt_sched_fail_streak.get("dt-v2"), 2)
        self.assertGreaterEqual(self.state._dt_sched_backoff_until["dt-v2"], before_2 + 600.0)

        # 1800s timeout still running sets finish_now + 300 backoff
        self.state._jobs["job-hung"] = {"job_id": "job-hung", "status": "running"}
        mono_calls = {"n": 0}

        def _fake_mono() -> float:
            mono_calls["n"] += 1
            return 0.0 if (mono_calls["n"] % 2 == 1) else 1801.0

        with (
            mock.patch.object(self.state.dws_bin, "detect", return_value={"installed": True, "version": "1.0.0", "bin_path": "/bin/dws"}),
            mock.patch.object(self.state, "start_sync_job", return_value={"job_id": "job-hung", "status": "running"}),
            mock.patch("wiki_context.console.time.monotonic", side_effect=_fake_mono),
        ):
            t_timeout = time.time()
            self.state.run_dingtalk_scheduled_sweep(force_all=True, inter_vault_delay_sec=0.0, poll_interval_sec=0.01)
        self.assertGreaterEqual(self.state._dt_sched_backoff_until["dt-v1"], t_timeout + 299.0)

    def test_groups_connect_privacy_barrier_and_auth_epoch_fencing(self) -> None:
        srv = create_console_server(self.state, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"{base}/api/bootstrap", timeout=5) as resp:
                csrf = json.loads(resp.read().decode("utf-8"))["csrfToken"]
            hdrs = {"X-WCTX-CSRF": csrf, "Content-Type": "application/json"}

            # 1. GET /api/integrations/dingtalk/groups
            fake_groups = {"groups": [{"conversation_id": "cid-b", "name": "B群", "conversation_type": "group"}], "complete": True}
            with mock.patch("wiki_context.console._list_dingtalk_groups_impl", return_value=fake_groups):
                req_g = urllib.request.Request(f"{base}/api/integrations/dingtalk/groups", headers={"X-WCTX-CSRF": csrf})
                with urllib.request.urlopen(req_g, timeout=5) as resp:
                    self.assertEqual(json.loads(resp.read().decode("utf-8")), fake_groups)

            # 2. Invalid llm_egress & empty allowlist -> 400
            for bad_body in (
                {"source_type": "dingtalk_chat", "filter": {"chat_scope_mode": "allowlist", "conversation_ids": []}, "sync_now": False},
                {"source_type": "dingtalk_chat", "filter": {"chat_scope_mode": "all_groups"}, "llm_egress": "bogus", "sync_now": False},
                {"source_type": "dingtalk_chat", "filter": {"chat_scope_mode": "allowlist", "conversation_ids": ["cid1"], "conversation_type": "dm"}, "sync_now": False},
            ):
                req_bad = urllib.request.Request(f"{base}/api/integrations/dingtalk/connect", data=json.dumps(bad_body).encode("utf-8"), headers=hdrs, method="POST")
                with self.assertRaises(urllib.error.HTTPError) as ctx_b:
                    urllib.request.urlopen(req_bad, timeout=5)
                with ctx_b.exception:
                    self.assertEqual(ctx_b.exception.code, 400)

            # 3. Connect dingtalk_chat default OFF, sorted allowlist dedupe, dt-chat- prefix
            req_c = urllib.request.Request(
                f"{base}/api/integrations/dingtalk/connect",
                data=json.dumps({
                    "source_type": "dingtalk_chat",
                    "name": "研发大群",
                    "filter": {"chat_scope_mode": "allowlist", "conversation_ids": ["cid-2", "cid-1", "cid-2"]},
                    "sync_now": False,
                }).encode("utf-8"),
                headers=hdrs,
                method="POST",
            )
            with urllib.request.urlopen(req_c, timeout=5) as resp:
                c_res = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(c_res["vault_id"].startswith("wiki-dt-chat"))
            self.assertEqual(c_res["target_id"], "allowlist:cid-1,cid-2")
            self.assertFalse(c_res["sensitive"])
            self.assertEqual(c_res["llm_egress"], "")
            chat_dir = Path(c_res["path"])
            raw_vj = json.loads((chat_dir / "vault.json").read_text(encoding="utf-8"))
            self.assertFalse(raw_vj["sensitive"])
            self.assertEqual(raw_vj["llm_egress"], "")

            # Seed secrets in sources/groups, WAL, mirrors/.previous, old gen-* index, wiki/ + wiki/digests/
            secret = "sk-live-1234567890ABCDEF123456"
            cfg_chat = VaultConfig.load(chat_dir)
            gfile = cfg_chat.sources_root / "groups" / "dev" / "2026-12" / "2026-12-20_dev_p01.md"
            gfile.parent.mkdir(parents=True, exist_ok=True)
            gfile.write_text(f"---\nsource_type: dingtalk_chat\nredaction_count: 0\n---\n\napi_key={secret}\n", encoding="utf-8")
            wal_p = chat_dir / WAL_DB_FILENAME
            con = _open_wal_db(wal_p)
            try:
                con.execute(
                    "INSERT INTO messages (conversation_id, msg_id, sent_ms, sender, body, reply_quote) VALUES (?, ?, ?, ?, ?, ?)",
                    ("cid-1", "m1", 1700000000000, "Alice", f"api_key={secret}", ""),
                )
                con.commit()
            finally:
                con.close()
            prev_m = cfg_chat.mirrors_root / ".previous" / "groups" / "old.md"
            prev_m.parent.mkdir(parents=True, exist_ok=True)
            prev_m.write_text(secret, encoding="utf-8")
            old_gen_1 = cfg_chat.index_root / "gen-old-1"
            old_gen_2 = cfg_chat.index_root / "gen-old-2"
            old_gen_1.mkdir(parents=True, exist_ok=True)
            old_gen_2.mkdir(parents=True, exist_ok=True)
            wiki_page = cfg_chat.wiki_root / "overview.md"
            wiki_digest = cfg_chat.wiki_root / "digests" / "groups" / "dev" / "2026-W51.md"
            wiki_page.parent.mkdir(parents=True, exist_ok=True)
            wiki_digest.parent.mkdir(parents=True, exist_ok=True)
            wiki_page.write_text(f"old wiki {secret}", encoding="utf-8")
            wiki_digest.write_text(f"old digest {secret}", encoding="utf-8")

            # 4. OFF->ON via POST /api/integrations/dingtalk/privacy
            req_priv = urllib.request.Request(
                f"{base}/api/integrations/dingtalk/privacy",
                data=json.dumps({"vault_id": c_res["vault_id"], "sensitive": True, "llm_egress": "only_local"}).encode("utf-8"),
                headers=hdrs,
                method="POST",
            )
            with urllib.request.urlopen(req_priv, timeout=15) as resp:
                p_res = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(p_res["ok"])
            self.assertEqual(p_res["redaction_state"], "complete")
            self.assertEqual(p_res["redaction_epoch"], 1)
            self.assertNotIn(secret, gfile.read_text(encoding="utf-8"))
            self.assertFalse(prev_m.exists())
            self.assertFalse(old_gen_1.exists())
            self.assertFalse(old_gen_2.exists())
            self.assertFalse(wiki_page.exists())
            self.assertFalse(wiki_digest.exists())
            self.assertTrue((chat_dir / ".quarantine" / "pre_redaction_e1" / "wiki" / "overview.md").is_file())
            self.assertTrue((chat_dir / ".quarantine" / "pre_redaction_e1" / "wiki" / "digests" / "groups" / "dev" / "2026-W51.md").is_file())
            con_chk = _open_wal_db(wal_p)
            try:
                body_wal = con_chk.execute("SELECT body FROM messages WHERE msg_id='m1'").fetchone()[0]
            finally:
                con_chk.close()
            self.assertNotIn(secret, body_wal)

            # 5. Existing vault reconnect downgrade -> 409 PRIVACY_CHANGE_REQUIRES_TOGGLE
            req_down = urllib.request.Request(
                f"{base}/api/integrations/dingtalk/connect",
                data=json.dumps({
                    "source_type": "dingtalk_chat",
                    "filter": {"chat_scope_mode": "allowlist", "conversation_ids": ["cid-1", "cid-2"]},
                    "sensitive": False,
                    "llm_egress": "allow",
                    "sync_now": False,
                }).encode("utf-8"),
                headers=hdrs,
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_d:
                urllib.request.urlopen(req_down, timeout=5)
            with ctx_d.exception:
                self.assertEqual(ctx_d.exception.code, 409)
                self.assertEqual(json.loads(ctx_d.exception.read().decode("utf-8"))["code"], "PRIVACY_CHANGE_REQUIRES_TOGGLE")

            # 6. Existing vault reconnect tighten -> returns redaction_state="pending", job=None
            req_tight = urllib.request.Request(
                f"{base}/api/integrations/dingtalk/connect",
                data=json.dumps({
                    "source_type": "dingtalk_chat",
                    "filter": {"chat_scope_mode": "allowlist", "conversation_ids": ["cid-1", "cid-2"]},
                    "llm_egress": "forbid",
                    "sync_now": True,
                }).encode("utf-8"),
                headers=hdrs,
                method="POST",
            )
            with urllib.request.urlopen(req_tight, timeout=5) as resp:
                t_res = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(t_res["redaction_state"], "pending")
            self.assertIsNone(t_res["job"])
            # Wait for background barrier thread to finish cleanly
            for th in list(self.state._redaction_threads.values()):
                th.join(timeout=10.0)
            self.assertEqual(VaultConfig.load(chat_dir).llm_egress, "forbid")
            self.assertEqual(VaultConfig.load(chat_dir).redaction_epoch, 2)

            # 7. Corrupt vault.json fails closed (never overwrites with False)
            (chat_dir / "vault.json").write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(ValueError):
                self.state.connect_dingtalk_source(
                    source_type="dingtalk_chat",
                    target_id="",
                    dt_filter={"chat_scope_mode": "allowlist", "conversation_ids": ["cid-1", "cid-2"]},
                    sync_now=False,
                )
            self.assertEqual((chat_dir / "vault.json").read_text(encoding="utf-8"), "{corrupt")

            # 7b. pending rejects sync/compile with 409 REDACTION_IN_PROGRESS & locked old gen stays pending_cleanup
            v_trash = self.root / "dt-trash"
            init_vault(v_trash, layout="zh", name="滞留测试")
            self.state._mutate_state(
                lambda tx: tx.console["vaults"].append({
                    "id": "dt-trash",
                    "kind": "local",
                    "source_type": "dingtalk_chat",
                    "sensitive": False,
                    "llm_egress": "",
                    "redaction_epoch": 0,
                    "redaction_state": "idle",
                    "path": str(v_trash),
                })
            )
            cfg_t = VaultConfig.load(v_trash)
            locked_gen = cfg_t.index_root / "gen-locked-1"
            locked_gen.mkdir(parents=True, exist_ok=True)
            real_rmtree = __import__("shutil").rmtree

            def _flaky_rmtree(p, *args, **kwargs):
                if Path(p).name == "gen-locked-1":
                    raise OSError("locked by reader")
                return real_rmtree(p, *args, **kwargs)

            with mock.patch("shutil.rmtree", side_effect=_flaky_rmtree):
                p_clean = self.state.set_dingtalk_vault_privacy("dt-trash", sensitive=True, llm_egress="only_local")
            self.assertEqual(p_clean["redaction_state"], "pending_cleanup")
            self.assertIn("gen-locked-1", p_clean["pending_cleanup"])

            # Mark pending and assert sync/compile reject with REDACTION_IN_PROGRESS
            self.state._update_vault_privacy_metadata("dt-trash", v_trash, {"redaction_state": "pending"})
            with self.assertRaises(ConflictError) as ctx_s:
                self.state.start_sync_job("dt-trash", trigger="manual")
            self.assertEqual(ctx_s.exception.code, "REDACTION_IN_PROGRESS")
            with self.assertRaises(ConflictError) as ctx_c:
                self.state.start_compile_job("dt-trash", trigger="manual")
            self.assertEqual(ctx_c.exception.code, "REDACTION_IN_PROGRESS")
            # Restore idle before tearDown retry thread runs
            self.state._update_vault_privacy_metadata("dt-trash", v_trash, {"redaction_state": "complete"})

            # 8. Auth epoch fencing: LOGGED_OUT never reports authenticated=True; LOGOUT_PARTIAL lets P2 switch & blocks P1
            dws_cfg = self.state.dws_bin.dws_cfg_dir
            dws_cfg.mkdir(parents=True, exist_ok=True)
            _write_auth_state_unlocked(dws_cfg, {
                "auth_epoch": 5,
                "state": "LOGGED_OUT",
                "revoked_profiles": ["p1"],
                "logged_out_all": True,
            })
            with (
                mock.patch.object(self.state.dws_bin, "detect", return_value={"installed": True, "version": "1.0.0", "bin_path": "/bin/dws"}),
                mock.patch.object(self.state, "_list_dingtalk_profiles_safe", return_value=[{"profile": "p1", "token_valid": True}]),
            ):
                st_out = self.state.get_dingtalk_status()
            self.assertFalse(st_out["authenticated"])
            self.assertEqual(st_out["auth_epoch"], 5)

            _write_auth_state_unlocked(dws_cfg, {
                "auth_epoch": 6,
                "state": "LOGOUT_PARTIAL",
                "revoked_profiles": ["p1"],
                "logged_out_all": False,
            })
            applied_stale, _ = self.state._update_dingtalk_config_if_epoch({"active_profile": "p2"}, expected_auth_epoch=5)
            self.assertFalse(applied_stale)
            applied_rev, _ = self.state._update_dingtalk_config_if_epoch({"active_profile": "p1"}, expected_auth_epoch=6)
            self.assertFalse(applied_rev)
            with mock.patch.object(self.state, "_list_dingtalk_profiles_safe", return_value=[{"profile": "p2", "corp_name": "Org2", "token_valid": True}]):
                sw = self.state.set_dingtalk_profile("p2")
            self.assertEqual(sw["active_profile"], "p2")
            self.assertEqual(self.state._get_dingtalk_config()["dingtalk_auth_epoch"], 6)
            self.assertEqual(read_auth_state(dws_cfg)["auth_epoch"], 6)

            # Reject stale epoch via direct call
            with self.assertRaises(ConflictError) as ctx_ep:
                self.state.set_dingtalk_profile("p1")
            self.assertEqual(ctx_ep.exception.code, "AUTH_EPOCH_CHANGED")
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3.0)

    def test_schedule_and_sync_all_http_endpoints(self) -> None:
        srv = create_console_server(self.state, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"{base}/api/bootstrap", timeout=5) as resp:
                csrf = json.loads(resp.read().decode("utf-8"))["csrfToken"]
            headers = {"X-WCTX-CSRF": csrf, "Content-Type": "application/json"}

            # Invalid interval -> 400
            req_bad = urllib.request.Request(
                f"{base}/api/integrations/dingtalk/schedule",
                data=json.dumps({"interval": "5m"}).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                urllib.request.urlopen(req_bad, timeout=5)
            with ctx_bad.exception:
                self.assertEqual(ctx_bad.exception.code, 400)

            with mock.patch.object(
                self.state.dws_bin,
                "detect",
                return_value={"installed": True, "version": "1.0.0", "bin_path": "/bin/dws"},
            ), mock.patch.object(self.state, "_list_dingtalk_profiles_safe", return_value=[]):
                # Switch interval to 1w -> persists and returns updated status
                req_ok = urllib.request.Request(
                    f"{base}/api/integrations/dingtalk/schedule",
                    data=json.dumps({"interval": "1w"}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req_ok, timeout=5) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["status"]["auto_sync_interval"], "1w")
                self.assertEqual(payload["status"]["auto_sync_interval_sec"], 7 * 86400)
                self.assertTrue(bool(payload["status"]["auto_sync_next_run_at"]))

                # Turn off -> next_run_at cleared and sweep disabled
                req_off = urllib.request.Request(
                    f"{base}/api/integrations/dingtalk/schedule",
                    data=json.dumps({"interval": "off"}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req_off, timeout=5) as resp:
                    off_payload = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(off_payload["status"]["auto_sync_interval"], "off")
                self.assertEqual(off_payload["status"]["auto_sync_next_run_at"], "")
                # Wait briefly for the wake-triggered background check to settle before invoking directly
                settle_deadline = time.monotonic() + 2.0
                while self.state._dt_sched_running and time.monotonic() < settle_deadline:
                    time.sleep(0.02)
                self.assertEqual(
                    self.state.run_dingtalk_scheduled_sweep(inter_vault_delay_sec=0.0)["reason"],
                    "disabled",
                )

                # Missing CSRF rejected with 403
                req_nc = urllib.request.Request(
                    f"{base}/api/integrations/dingtalk/sync-all",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_nc:
                    urllib.request.urlopen(req_nc, timeout=5)
                with ctx_nc.exception:
                    self.assertEqual(ctx_nc.exception.code, 403)

                # Trigger sync-all returns vault count and wakes scheduler
                with mock.patch.object(
                    self.state,
                    "sync_registered_vault",
                    side_effect=lambda vid, force=False: {"vault_id": vid, "converted": 0, "index": {"noop": True}},
                ):
                    req_all = urllib.request.Request(
                        f"{base}/api/integrations/dingtalk/sync-all",
                        data=b"{}",
                        headers=headers,
                        method="POST",
                    )
                    with urllib.request.urlopen(req_all, timeout=5) as resp:
                        all_payload = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(all_payload["ok"])
                    self.assertEqual(all_payload["vault_count"], 3)
                    # Wait briefly for wake sweep to finish before tearDown closes state
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline:
                        if not self.state._dt_sched_manual_sweep and not self.state._dt_sched_running:
                            if self.state._get_dingtalk_config().get("auto_sync_last_run_at"):
                                break
                        time.sleep(0.05)
                    self.assertTrue(bool(self.state._get_dingtalk_config().get("auto_sync_last_run_at")))
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3.0)

    def test_schedule_change_anchors_without_immediate_sweep_and_chat_lookback_api(self) -> None:
        # Clear dt-v1 sync timestamp so it would otherwise look immediately overdue
        def _clear_ts(tx):
            for v in tx.console.get("vaults") or []:
                if isinstance(v, dict) and v.get("id") == "dt-v1":
                    v["dingtalk_last_synced_at"] = ""

        self.state._mutate_state(_clear_ts)
        srv = create_console_server(self.state, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"{base}/api/bootstrap", timeout=5) as resp:
                csrf = json.loads(resp.read().decode("utf-8"))["csrfToken"]
            headers = {"X-WCTX-CSRF": csrf, "Content-Type": "application/json"}

            with (
                mock.patch.object(
                    self.state.dws_bin,
                    "detect",
                    return_value={"installed": True, "version": "1.0.0", "bin_path": "/bin/dws"},
                ),
                mock.patch.object(self.state, "_list_dingtalk_profiles_safe", return_value=[]),
                mock.patch.object(self.state, "sync_registered_vault") as mock_sync,
            ):
                t0 = time.time()
                req_sched = urllib.request.Request(
                    f"{base}/api/integrations/dingtalk/schedule",
                    data=json.dumps({"interval": "1h"}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req_sched, timeout=5) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(payload["ok"])
                next_iso = payload["status"]["auto_sync_next_run_at"]
                next_ts = datetime.fromisoformat(next_iso).timestamp()
                self.assertGreaterEqual(next_ts, t0 + 3590.0)
                time.sleep(0.15)
                mock_sync.assert_not_called()
                self.assertEqual(
                    self.state.run_dingtalk_scheduled_sweep(inter_vault_delay_sec=0.0)["reason"],
                    "none_due",
                )

                # Invalid lookback days rejected with 400
                for bad_days in (0, 400):
                    req_bad = urllib.request.Request(
                        f"{base}/api/integrations/dingtalk/connect",
                        data=json.dumps({
                            "source_type": "dingtalk_chat",
                            "filter": {"chat_scope_mode": "allowlist", "conversation_ids": ["cid_lb"], "days": bad_days},
                            "sync_now": False,
                        }).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_b:
                        urllib.request.urlopen(req_bad, timeout=5)
                    with ctx_b.exception:
                        self.assertEqual(ctx_b.exception.code, 400)

                # Valid chat lookback days persisted on connect and exposed in status
                req_c = urllib.request.Request(
                    f"{base}/api/integrations/dingtalk/connect",
                    data=json.dumps({
                        "source_type": "dingtalk_chat",
                        "name": "回溯群",
                        "filter": {"chat_scope_mode": "allowlist", "conversation_ids": ["cid_lb"], "days": 30},
                        "sync_now": False,
                    }).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req_c, timeout=5) as resp:
                    c_res = json.loads(resp.read().decode("utf-8"))
                vid = c_res["vault_id"]
                rec = self.state.get_vault_record(vid)
                self.assertEqual(rec["dingtalk_filter"]["days"], 30)
                st = self.state.get_dingtalk_status()
                cv = next(v for v in st["connected_vaults"] if v["vault_id"] == vid)
                self.assertEqual(cv["lookback_days"], 30)

                # POST /api/integrations/dingtalk/chat-lookback updates days and triggers forced manual sync
                with mock.patch.object(self.state, "start_sync_job", return_value={"job_id": "j-lb", "status": "running"}) as mock_job:
                    req_lb = urllib.request.Request(
                        f"{base}/api/integrations/dingtalk/chat-lookback",
                        data=json.dumps({"vault_id": vid, "days": 90, "resync": True}).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    with urllib.request.urlopen(req_lb, timeout=5) as resp:
                        lb_res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(lb_res["ok"])
                self.assertEqual(lb_res["days"], 90)
                self.assertEqual(lb_res["job"]["job_id"], "j-lb")
                mock_job.assert_called_once_with(vid, force=True, trigger="manual")
                self.assertEqual(self.state.get_vault_record(vid)["dingtalk_filter"]["days"], 90)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3.0)


if __name__ == "__main__":
    unittest.main()
