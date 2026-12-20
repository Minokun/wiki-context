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

from wiki_context.console import (  # noqa: E402
    DINGTALK_AUTO_SYNC_INTERVALS,
    ConsoleState,
    compute_due_dingtalk_vaults,
    create_console_server,
    normalize_dingtalk_sync_interval,
)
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

        # Auth failure aborts remaining vaults early and stores last_error
        auth_calls: list[str] = []

        def fake_auth_fail(vid: str, *, force: bool = False):
            auth_calls.append(vid)
            raise RuntimeError("DingTalk auth token expired (401)")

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
            self.assertEqual(len(auth_calls), 1)
            self.assertIn("401", self.state._get_dingtalk_config().get("auto_sync_last_error", ""))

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


if __name__ == "__main__":
    unittest.main()
