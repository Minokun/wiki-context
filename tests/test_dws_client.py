from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from wiki_context.dws_client import (
    AUTH_STATES,
    CMD_LOCK_FILENAME,
    LOGIN_LOCK_FILENAME,
    LOGIN_STATE_FILENAME,
    DingTalkLoginManager,
    DwsBinaryManager,
    DwsError,
    DwsReadOnlyRunner,
    DwsWriteBlockedError,
    _build_dws_argv,
    _build_isolated_dws_env,
    _parse_profiles_payload,
    _terminate_pid_group,
    compute_needs_profile_pick,
    is_remote_client,
    read_auth_state,
)
from wiki_context.state_lock import file_lock
from wiki_context.qr_svg import (
    _V_SPECS_M,
    _build_base_matrix,
    encode_qr_matrix,
    render_qr_svg,
    render_qr_svg_data_uri,
)


class _FakePopen:
    def __init__(self, stdout_lines: list[str], *, exit_code: int = 0, block_event: threading.Event | None = None):
        self.pid = 42000 + id(self) % 1000
        self.stdout = io.StringIO("\n".join(stdout_lines) + ("\n" if stdout_lines else ""))
        self.stderr = io.StringIO("")
        self._exit_code = exit_code
        self._block_event = block_event
        self._terminated = threading.Event()
        self.killed = False

    def poll(self) -> int | None:
        if self._terminated.is_set():
            return -15
        if self._block_event is not None and not self._block_event.is_set():
            return None
        return self._exit_code

    def wait(self, timeout: float | None = None) -> int:
        if self._terminated.is_set():
            return -15
        if self._block_event is not None:
            finished = self._block_event.wait(timeout=timeout)
            if not finished and not self._terminated.is_set():
                raise subprocess.TimeoutExpired(cmd="fake-dws", timeout=timeout or 0)
            if self._terminated.is_set():
                return -15
        return self._exit_code

    def kill(self) -> None:
        self.killed = True
        self._terminated.set()
        if self._block_event is not None:
            self._block_event.set()


class TestQrSvg(unittest.TestCase):
    def test_valid_svg_data_uri_and_no_script(self) -> None:
        uri = render_qr_svg_data_uri("https://login.dingtalk.com/device?code=ABCD-1234")
        self.assertTrue(uri.startswith("data:image/svg+xml;base64,"))
        svg = base64.b64decode(uri.split(",", 1)[1]).decode("utf-8")
        self.assertIn("<svg", svg)
        self.assertIn("<path", svg)
        self.assertNotIn("<script", svg.lower())
        self.assertNotIn("href=", svg.lower())
        self.assertNotIn("src=", svg.lower())
        self.assertNotIn("url(", svg.lower())
        self.assertNotIn("https://", svg.lower())

    def test_matrix_dimensions_and_overflow(self) -> None:
        mat = encode_qr_matrix("hello world")
        self.assertGreaterEqual(len(mat), 21)
        self.assertEqual(len(mat), len(mat[0]))
        # Verify exact free-module geometry matches ISO/IEC 18004 V1-V16 ECC-M total_codewords
        for ver in range(1, 17):
            _modules, is_func = _build_base_matrix(ver)
            free_bits = sum(1 for row in is_func for cell in row if not cell)
            self.assertEqual(free_bits // 8, _V_SPECS_M[ver][0], msg=f"Geometry mismatch at V{ver}")
        # Verify real 214-byte DingTalk PAT authorization URL encodes cleanly
        pat_url = (
            "https://open-dev.dingtalk.com/fe/old?hash=%23%2FpersonalAuthorization%3F"
            "flowId%3D1d0d0d309f10429990267628a323a000%26userCode%3DP9P7-QEN4"
            "#/personalAuthorization?flowId=1d0d0d309f10429990267628a323a000&userCode=P9P7-QEN4"
        )
        pat_uri = render_qr_svg_data_uri(pat_url)
        self.assertTrue(pat_uri.startswith("data:image/svg+xml;base64,"))
        # Verify bottom-left format bit order mirrors top-left horizontal row 8
        pat_mat = encode_qr_matrix(pat_url)
        sz = len(pat_mat)
        for i in range(6):
            self.assertEqual(pat_mat[sz - 1 - i][8], pat_mat[8][i])
        self.assertEqual(pat_mat[sz - 7][8], pat_mat[8][7])
        with self.assertRaises(ValueError):
            render_qr_svg("x" * 451)


class TestDwsClientSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.cfg_dir = Path(self.tmp.name)
        self.fake_bin = self.cfg_dir / "bin" / ("dws.exe" if os.name == "nt" else "dws")
        self.fake_bin.parent.mkdir(parents=True, exist_ok=True)
        self.fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.fake_bin.chmod(0o755)
        self.bin_mgr = DwsBinaryManager(self.cfg_dir, version_runner=lambda _c: (0, "dws version v1.0.73", ""))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_write_commands_and_forbidden_flags_blocked(self) -> None:
        called: list[list[str]] = []

        def _fake_run(cmd, **_kwargs):
            called.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        runner = DwsReadOnlyRunner(self.bin_mgr, subprocess_run=_fake_run)
        blocked_cases = [
            ("auth", "logout", []),
            ("auth", "logout", ["--profile", "c1:u1"]),
            ("chat", "message", ["send", "--text", "hi"]),
            ("chat", "message", ["--start", "2026-12-01"]),
            ("chat", "+messages-send", ["--group", "test", "--text", "hi"]),
            ("chat", "+dm", ["--to", "alice", "--text", "hi"]),
            ("mail", "send", []),
            ("ding", "send", []),
            ("oa", "approve", []),
            ("wiki", "+node-delete", ["--workspace", "w1", "--node", "n1"]),
            ("minutes", "tag", ["create", "--name", "foo"]),
            ("chat", "+at-me", ["--yes"]),
            ("chat", "+at-me", ["-y"]),
            ("doc", "+fetch", ["--node", "n1", "--force"]),
            ("minutes", "+export-pack", ["--id", "t1", "--include-media", "--output", "./pack"]),
            ("sheet", "create", ["--title", "x"]),
            ("sheet", "range", ["update", "--node", "n1", "--range", "A1:B2"]),
            ("sheet", "range", ["clear", "--node", "n1"]),
            ("aitable", "+base-delete", ["--base-id", "b1"]),
            ("aitable", "table", ["delete", "--base-id", "b1", "--table-id", "t1"]),
            ("aitable", "record", ["create", "--base-id", "b1", "--table-id", "t1"]),
            ("aitable", "record", ["delete", "--base-id", "b1", "--table-id", "t1"]),
        ]
        for svc, sub, args in blocked_cases:
            with self.assertRaises(DwsWriteBlockedError, msg=f"Should block {svc} {sub} {args}"):
                runner.run_json(svc, sub, args)
        self.assertEqual(called, [])

        # Read-only chat/message list-all, sheet & aitable subcommands MUST be allowed
        allowed_cases = [
            ("chat", "message", ["list-all", "--start", "2026-12-01T00:00:00+08:00", "--end", "2026-12-02T00:00:00+08:00"]),
            ("sheet", "list", ["--node", "n1"]),
            ("sheet", "info", ["--node", "n1", "--sheet-id", "s1"]),
            ("sheet", "range", ["read", "--node", "n1", "--sheet-id", "s1", "--range", "A1:C5"]),
            ("sheet", "range", ["get", "--node", "n1", "--sheet-id", "s1"]),
            ("aitable", "+base-get", ["--base-id", "b1"]),
            ("aitable", "table", ["list", "--base-id", "b1"]),
            ("aitable", "table", ["get", "--base-id", "b1", "--table-ids", "t1"]),
            ("aitable", "record", ["list", "--base-id", "b1", "--table-id", "t1", "--limit", "10"]),
            ("aitable", "record", ["query", "--base-id", "b1", "--table-id", "t1"]),
            ("aitable", "record", ["get", "--base-id", "b1", "--table-id", "t1", "--record-id", "r1"]),
        ]
        for svc, sub, args in allowed_cases:
            self.assertEqual(runner.run_json(svc, sub, args), {})
        self.assertEqual(len(called), len(allowed_cases))

    def test_allowlisted_command_uses_isolated_env_and_profile(self) -> None:
        captured: dict[str, object] = {}

        def _fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs["env"]
            captured["shell"] = kwargs["shell"]
            return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")

        runner = DwsReadOnlyRunner(self.bin_mgr, subprocess_run=_fake_run)
        res = runner.run_json("chat", "+at-me", ["--days", "3"], profile="corp1:user1")
        self.assertEqual(res, {"ok": True})
        self.assertFalse(captured["shell"])
        self.assertEqual(captured["env"]["DWS_CONFIG_DIR"], str(self.bin_mgr.dws_home / ".dws"))
        self.assertEqual(captured["env"]["DWS_DISABLE_KEYCHAIN"], "1")
        self.assertEqual(captured["env"]["DWS_ALLOW_SEND"], "0")
        self.assertIn("--profile", captured["cmd"])
        self.assertIn("corp1:user1", captured["cmd"])

    def test_python_wrapper_uses_dash_S_and_isolated_env(self) -> None:
        wrapper = self.cfg_dir / "bin" / "dws-py"
        wrapper.write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
        wrapper.chmod(0o755)
        with mock.patch("wiki_context.dws_client._find_system_python3", return_value="/usr/bin/python3"):
            argv = _build_dws_argv(str(wrapper), ["profile", "list"])
        self.assertEqual(argv, ["/usr/bin/python3", "-S", str(wrapper), "profile", "list"])

        with mock.patch.dict("os.environ", {"_PYI_ARCHIVE_FILE": "/fake/wctx", "PYTHONHOME": "/fake"}, clear=False):
            env = _build_isolated_dws_env(self.bin_mgr.dws_home)
        self.assertNotIn("_PYI_ARCHIVE_FILE", env)
        self.assertNotIn("PYTHONHOME", env)
        self.assertEqual(env["DWS_DISABLE_KEYCHAIN"], "1")
        self.assertEqual(env["DWS_ALLOW_SEND"], "0")
        self.assertTrue(env["DWS_GUARD_HOME"].endswith(".dws"))
        self.assertEqual(env["DWS_CONFIG_DIR"], str(self.bin_mgr.dws_home / ".dws"))

    def test_parse_profiles_status_expired(self) -> None:
        parsed = _parse_profiles_payload(
            {
                "profiles": [
                    {"corpId": "c1", "userId": "u1", "status": "expired"},
                    {"corpId": "c2", "userId": "u2", "status": "active"},
                ]
            }
        )
        self.assertEqual(len(parsed), 2)
        self.assertFalse(parsed[0]["token_valid"])
        self.assertTrue(parsed[1]["token_valid"])

    def test_stage_dir_rejects_traversal_and_oversized_file(self) -> None:
        def _fake_run(cmd, **kwargs):
            cwd = Path(kwargs["cwd"])
            out_file = cwd / "downloads" / "big.bin"
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_bytes(b"a" * 4096)
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        runner = DwsReadOnlyRunner(self.bin_mgr, subprocess_run=_fake_run, max_stage_file_bytes=1024)
        with self.assertRaises(DwsWriteBlockedError):
            runner.run_in_stage_dir(
                "drive", "+download", lambda rel: ["--node", "n1", "--output", rel], rel_output="../escape.pdf"
            )
        with self.assertRaises(DwsError) as ctx:
            runner.run_in_stage_dir(
                "drive", "+download", lambda rel: ["--node", "n1", "--output", rel], rel_output="downloads/big.bin"
            )
        self.assertEqual(ctx.exception.reason, "file_too_large")

    def test_remote_client_detection_and_forced_device_flow(self) -> None:
        self.assertFalse(is_remote_client(client_ip="127.0.0.1", host="127.0.0.1:8090"))
        self.assertTrue(is_remote_client(client_ip="100.64.0.9", host="127.0.0.1:8090"))
        self.assertTrue(is_remote_client(client_ip="127.0.0.1", host="127.0.0.1:8090", forwarded_for="10.0.0.5"))
        self.assertTrue(is_remote_client(client_ip="127.0.0.1", host="wiki.example.com"))

        seen_cmds: list[list[str]] = []

        def _fake_popen(cmd, **_kwargs):
            seen_cmds.append(cmd)
            return _FakePopen(
                [json.dumps({"verification_uri": "https://login.dingtalk.com/d?c=1", "user_code": "AB12-CD34", "expires_in": 180})],
                exit_code=0,
            )

        runner = DwsReadOnlyRunner(
            self.bin_mgr,
            subprocess_run=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout='{"profiles":[]}', stderr=""),
        )
        mgr = DingTalkLoginManager(self.bin_mgr, runner, popen_factory=_fake_popen, register_atexit=False)
        st = mgr.start_login(mode="loopback", remote_client=True)
        self.assertEqual(st["mode_used"], "device")
        self.assertTrue(st["mode_forced"])
        self.assertIn("--device", seen_cmds[0])
        self.assertIn("--no-browser", seen_cmds[0])
        self.assertTrue(st["qr_svg_data_uri"].startswith("data:image/svg+xml;base64,"))
        mgr.shutdown()

    def test_real_device_stderr_and_loopback_flags(self) -> None:
        real_stderr = [
            "● Step 1: 请求设备授权码...",
            "  授权码: RGPT-HHJZ",
            "  授权码将在 900 秒后过期。",
            "  授权链接（已填入授权码）：",
            "https://login.dingtalk.com/oauth2/device/verify.htm?caller=dws&callerUmt=P1gA6Ld47uWgb3-vZkplm2TbTy4F9kGSEyub974E0FO_ziwC9Ko5ZGUtb5DWFDknxDKqEcJCjUZn1qYB8u7qtlnm&user_code=RGPT-HHJZ",
            "  手动输入授权码的链接：",
            "https://login.dingtalk.com/oauth2/device/verify.htm?caller=dws&callerUmt=P1gA6Ld47uWgb3-vZkplm2TbTy4F9kGSEyub974E0FO_ziwC9Ko5ZGUtb5DWFDknxDKqEcJCjUZn1qYB8u7qtlnm",
            "● Step 2: 等待用户授权...",
        ]
        seen_cmds: list[list[str]] = []

        def _fake_popen(cmd, **_kwargs):
            seen_cmds.append(cmd)
            p = _FakePopen([], block_event=threading.Event())
            p.stderr = io.StringIO("\n".join(real_stderr) + "\n")
            return p

        runner = DwsReadOnlyRunner(
            self.bin_mgr,
            subprocess_run=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout='{"profiles":[]}', stderr=""),
        )
        mgr = DingTalkLoginManager(self.bin_mgr, runner, popen_factory=_fake_popen, register_atexit=False)
        before = time.time()
        try:
            st = mgr.start_login(mode="device", remote_client=False)
            self.assertIn("--device", seen_cmds[0])
            self.assertIn("--no-browser", seen_cmds[0])
            self.assertEqual(st["state"], "WAITING_SCAN")
            self.assertEqual(st["user_code"], "RGPT-HHJZ")
            self.assertIn("user_code=RGPT-HHJZ", st["verification_uri"])
            self.assertTrue(st["qr_svg_data_uri"].startswith("data:image/svg+xml;base64,"))
            self.assertGreaterEqual(st["expires_at"], int(before + 880))
            self.assertLessEqual(st["expires_at"], int(before + 930))

            # Explicit loopback on local client must omit both --device and --no-browser
            mgr.start_login(mode="loopback", remote_client=False)
            self.assertNotIn("--device", seen_cmds[1])
            self.assertNotIn("--no-browser", seen_cmds[1])
        finally:
            mgr.shutdown()

    def test_concurrent_login_supersedes_old_process_and_cancel(self) -> None:
        block1 = threading.Event()
        block2 = threading.Event()
        procs: list[_FakePopen] = []

        def _fake_popen(_cmd, **_kwargs):
            blk = block1 if len(procs) == 0 else block2
            p = _FakePopen(
                [json.dumps({"verification_uri": "https://login.dingtalk.com/device", "user_code": "CODE-9999"})],
                block_event=blk,
            )
            procs.append(p)
            return p

        profile_payload = json.dumps(
            {
                "profiles": [
                    {"corpId": "c1", "corpName": "Org A", "userId": "u1", "userName": "Alice", "isOrgCurrent": False},
                    {"corpId": "c2", "corpName": "Org B", "userId": "u1", "userName": "Alice", "isOrgCurrent": False},
                ]
            }
        )
        runner = DwsReadOnlyRunner(
            self.bin_mgr,
            subprocess_run=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout=profile_payload, stderr=""),
        )
        mgr = DingTalkLoginManager(self.bin_mgr, runner, popen_factory=_fake_popen, register_atexit=False)
        with mock.patch("wiki_context.dws_client._terminate_process_group") as term_mock:
            s1 = mgr.start_login(mode="device")
            self.assertEqual(s1["state"], "WAITING_SCAN")
            s2 = mgr.start_login(mode="device")
            self.assertEqual(s2["state"], "WAITING_SCAN")
            self.assertEqual(term_mock.call_count, 1)
            self.assertEqual(mgr.get_status(s1["session_id"])["state"], "CANCELLED")
            canceled = mgr.cancel_login(s2["session_id"])
            self.assertEqual(canceled["state"], "CANCELLED")
            self.assertEqual(term_mock.call_count, 2)
        block1.set()
        block2.set()

        # Verify multi-org profile pick flag
        self.assertTrue(
            compute_needs_profile_pick(
                [
                    {"profile": "c1:u1", "corp_id": "c1", "is_org_current": True},
                    {"profile": "c2:u1", "corp_id": "c2", "is_org_current": True},
                ]
            )
        )
        self.assertFalse(
            compute_needs_profile_pick(
                [
                    {"profile": "c1:u1", "corp_id": "c1", "is_org_current": True},
                    {"profile": "c2:u1", "corp_id": "c2", "is_org_current": True},
                ],
                active_profile="c1:u1",
            )
        )

    def test_pat_batch_auth_pending_transitions_cleanly(self) -> None:
        pat_payload = (
            '● Step 3: 使用授权码换取 Access Token... '
            '● Step 4: 检查组织 CLI 授权状态... '
            '{"code":"PAT_BATCH_AUTH_PENDING","data":{"agentCode":"dingmbw5n9ktkkbbjv3g",'
            '"code":"PAT_BATCH_AUTH_PENDING","expiresInSeconds":3600,'
            '"flowId":"1d0d0d309f10429990267628a323a000",'
            '"message":"部分权限需要用户确认","success":false,'
            '"uri":"https://open-dev.dingtalk.com/fe/old?hash=%23%2FpersonalAuthorization%3F'
            'flowId%3D1d0d0d309f10429990267628a323a000%26userCode%3DP9P7-QEN4'
            '#/personalAuthorization?flowId=1d0d0d309f10429990267628a323a000&userCode=P9P7-QEN4",'
            '"userCode":"P9P7-QEN4"},"success":false}'
        )
        profile_json = json.dumps(
            {
                "profiles": [
                    {
                        "corpId": "dingde96",
                        "corpName": "测试企业",
                        "userId": "u1",
                        "userName": "武晓坤",
                        "isOrgCurrent": True,
                        "status": "active",
                    }
                ]
            }
        )
        runner = DwsReadOnlyRunner(
            self.bin_mgr,
            subprocess_run=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout=profile_json, stderr=""),
        )
        mgr = DingTalkLoginManager(
            self.bin_mgr,
            runner,
            popen_factory=lambda _c, **_kw: _FakePopen([pat_payload], exit_code=1),
            register_atexit=False,
        )
        st = mgr.start_login(mode="device")
        # Wait briefly for monitor thread if it had not completed inside ready_evt
        for _ in range(30):
            if st["state"] == "PAT_PENDING":
                break
            time.sleep(0.05)
            st = mgr.get_status(st["session_id"])
        self.assertEqual(st["state"], "PAT_PENDING")
        self.assertEqual(st["error"], "")
        self.assertEqual(st["pat_user_code"], "P9P7-QEN4")
        self.assertEqual(len(st["profiles"]), 1)
        self.assertTrue(st["pat_qr_svg_data_uri"].startswith("data:image/svg+xml;base64,"))
        mgr.shutdown()

    def test_oversized_device_uri_degrades_qr_gracefully(self) -> None:
        long_url = "https://login.dingtalk.com/device?" + ("a" * 460)
        runner = DwsReadOnlyRunner(
            self.bin_mgr,
            subprocess_run=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout='{"profiles":[]}', stderr=""),
        )
        mgr = DingTalkLoginManager(
            self.bin_mgr,
            runner,
            popen_factory=lambda _c, **_kw: _FakePopen(
                [json.dumps({"verification_uri": long_url, "user_code": "LONG-1234"})],
                block_event=threading.Event(),
            ),
            register_atexit=False,
        )
        try:
            st = mgr.start_login(mode="device")
            self.assertEqual(st["state"], "WAITING_SCAN")
            self.assertEqual(st["qr_svg_data_uri"], "")
            self.assertEqual(st["user_code"], "LONG-1234")
            self.assertEqual(st["verification_uri"], long_url)
        finally:
            mgr.shutdown()

    def test_explicit_dws_home_ignores_env_and_keeps_guards(self) -> None:
        custom_home = self.cfg_dir / "custom_dws_home"
        other_env_dir = self.cfg_dir / "other_env_dir"
        with mock.patch.dict(
            os.environ,
            {"DWS_CONFIG_DIR": str(other_env_dir), "DWS_ALLOW_SEND": "1"},
            clear=False,
        ):
            mgr = DwsBinaryManager(self.cfg_dir, dws_home=custom_home, version_runner=lambda _c: (0, "v1.0.0", ""))
            self.assertEqual(mgr.dws_home, custom_home.resolve())
            self.assertEqual(mgr.dws_cfg_dir, custom_home.resolve() / ".dws")
            captured: dict[str, object] = {}

            def _fake_run(cmd, **kwargs):
                captured["env"] = kwargs["env"]
                return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

            runner = DwsReadOnlyRunner(mgr, subprocess_run=_fake_run)
            runner.run_json("auth", "status", [])
            env = captured["env"]
            assert isinstance(env, dict)
            self.assertEqual(env["DWS_CONFIG_DIR"], str(custom_home.resolve() / ".dws"))
            self.assertNotEqual(env["DWS_CONFIG_DIR"], str(other_env_dir))
            self.assertEqual(env["DWS_ALLOW_SEND"], "0")
            self.assertTrue(env["DWS_GUARD_HOME"])

    def test_single_layer_cmd_lock_no_deadlock_and_busy_translation(self) -> None:
        enter_counts = {"cmd": 0}
        timeouts: list[float] = []
        orig_file_lock = file_lock

        def _counting_lock(lp, *, blocking=True, timeout=15.0, busy_message="busy"):
            if Path(lp).name == CMD_LOCK_FILENAME:
                enter_counts["cmd"] += 1
                timeouts.append(timeout)
            return orig_file_lock(lp, blocking=blocking, timeout=timeout, busy_message=busy_message)

        def _fake_run(cmd, **kwargs):
            cwd = Path(kwargs["cwd"])
            f = cwd / "pack" / "summary.md"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("ok", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

        runner = DwsReadOnlyRunner(self.bin_mgr, subprocess_run=_fake_run)
        with mock.patch("wiki_context.dws_client.file_lock", side_effect=_counting_lock):
            _res, sdir, files = runner.run_in_stage_dir(
                "minutes",
                "+export-pack",
                lambda rel: ["--id", "t1", "--output", rel],
                rel_output="./pack",
                timeout_sec=180,
            )
            try:
                self.assertEqual(len(files), 1)
                self.assertEqual(enter_counts["cmd"], 1)
                self.assertEqual(timeouts, [220.0])  # max(60, 180 + 40)
            finally:
                import shutil
                shutil.rmtree(sdir, ignore_errors=True)

        # Short timeout contention translates RuntimeError -> retryable dws_busy DwsError
        def _busy_lock(*_args, **_kwargs):
            raise RuntimeError("lock busy")

        with mock.patch("wiki_context.dws_client.file_lock", side_effect=_busy_lock):
            with self.assertRaises(DwsError) as ctx:
                runner.run_json("auth", "status", [])
            self.assertEqual(ctx.exception.category, "api")
            self.assertEqual(ctx.exception.reason, "dws_busy")
            self.assertTrue(ctx.exception.retryable)

        # DwsError inside subprocess must NOT be swallowed as dws_busy
        def _err_run(cmd, **_kwargs):
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr=json.dumps({"error": {"code": 403, "category": "auth", "reason": "denied", "message": "forbidden"}})
            )

        err_runner = DwsReadOnlyRunner(self.bin_mgr, subprocess_run=_err_run)
        with self.assertRaises(DwsError) as ctx2:
            err_runner.run_json("auth", "status", [])
        self.assertEqual(ctx2.exception.reason, "denied")

    def test_logout_missing_bin_single_profile_and_fail_closed(self) -> None:
        # 1. Missing binary still increments auth_epoch and transitions to LOGGED_OUT
        empty_cfg = self.cfg_dir / "empty_cfg"
        empty_mgr = DwsBinaryManager(empty_cfg, bin_locator=lambda _n: None)
        empty_runner = DwsReadOnlyRunner(empty_mgr, subprocess_run=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no run")))
        empty_login = DingTalkLoginManager(empty_mgr, empty_runner, register_atexit=False)
        res_missing = empty_login.logout(profile="c1:u1")
        self.assertTrue(res_missing["ok"])
        self.assertEqual(res_missing["auth_epoch"], 1)
        self.assertEqual(res_missing["state"], "LOGGED_OUT")
        disk_missing = read_auth_state(empty_mgr.dws_cfg_dir)
        self.assertEqual(disk_missing["auth_epoch"], 1)
        self.assertEqual(disk_missing["state"], "LOGGED_OUT")
        self.assertTrue(disk_missing["logged_out_all"])

        # 2. Single-profile logout keeps valid P2 ACTIVE while keeping P1 fenced in revoked_profiles
        seen_cmds: list[list[str]] = []

        def _two_prof_run(cmd, **_kwargs):
            seen_cmds.append(list(cmd))
            if "logout" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "profiles": [
                            {"corpId": "c1", "userId": "u1", "status": "active"},  # still listed!
                            {"corpId": "c2", "userId": "u2", "status": "active"},
                        ]
                    }
                ),
                stderr="",
            )

        runner = DwsReadOnlyRunner(self.bin_mgr, subprocess_run=_two_prof_run)
        mgr = DingTalkLoginManager(self.bin_mgr, runner, register_atexit=False)
        res = mgr.logout(profile="c1:u1", all_accounts=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["state"], "ACTIVE")
        self.assertEqual(res["auth_epoch"], 1)
        self.assertEqual(len(seen_cmds), 2)
        self.assertIn("logout", seen_cmds[0])
        self.assertIn("profile", seen_cmds[1])
        disk = read_auth_state(self.bin_mgr.dws_cfg_dir)
        self.assertEqual(disk["state"], "ACTIVE")
        self.assertFalse(disk["logged_out_all"])
        self.assertIn("c1:u1", disk["revoked_profiles"])
        self.assertNotIn("c2:u2", disk["revoked_profiles"])
        # File permission on POSIX must be 0600
        if os.name != "nt":
            mode = (self.bin_mgr.dws_cfg_dir / LOGIN_STATE_FILENAME).stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)

        # 3. Non-zero exit from auth logout remains fail-closed LOGOUT_PARTIAL with revoked_profiles updated
        def _fail_logout_run(cmd, **_kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="logout failed")

        fail_runner = DwsReadOnlyRunner(self.bin_mgr, subprocess_run=_fail_logout_run)
        fail_mgr = DingTalkLoginManager(self.bin_mgr, fail_runner, register_atexit=False)
        with self.assertRaises(DwsError):
            fail_mgr.logout(profile="c2:u2", all_accounts=False)
        disk_fail = read_auth_state(self.bin_mgr.dws_cfg_dir)
        self.assertEqual(disk_fail["state"], "LOGOUT_PARTIAL")
        self.assertEqual(disk_fail["auth_epoch"], 2)
        self.assertIn("c1:u1", disk_fail["revoked_profiles"])
        self.assertIn("c2:u2", disk_fail["revoked_profiles"])

        # 4. Logout all clears to LOGGED_OUT
        res_all = mgr.logout(all_accounts=True)
        self.assertEqual(res_all["state"], "LOGGED_OUT")
        self.assertEqual(res_all["auth_epoch"], 3)
        disk_all = read_auth_state(self.bin_mgr.dws_cfg_dir)
        self.assertTrue(disk_all["logged_out_all"])

    def test_auth_epoch_fencing_blocks_stale_login_and_relogin_only_clears_valid(self) -> None:
        fetch_calls = 0
        block = threading.Event()

        def _run_profiles(cmd, **_kwargs):
            nonlocal fetch_calls
            if "logout" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
            fetch_calls += 1
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "profiles": [
                            {"corpId": "c1", "userId": "u1", "status": "active"},
                            {"corpId": "c2", "userId": "u2", "status": "expired"},
                        ]
                    }
                ),
                stderr="",
            )

        runner = DwsReadOnlyRunner(self.bin_mgr, subprocess_run=_run_profiles)
        mgr = DingTalkLoginManager(
            self.bin_mgr,
            runner,
            popen_factory=lambda _c, **_kw: _FakePopen(
                [json.dumps({"verification_uri": "https://login.dingtalk.com/d?c=1", "user_code": "EP12-3456"})],
                block_event=block,
            ),
            register_atexit=False,
        )
        # Seed revoked profiles c1:u1 and c2:u2
        with mock.patch("wiki_context.dws_client._terminate_pid_group"):
            mgr.logout(profile="c1:u1")
            mgr.logout(profile="c2:u2")

        # Start login -> monitor blocked on `block`
        s1 = mgr.start_login(mode="device")
        self.assertEqual(s1["state"], "WAITING_SCAN")
        self.assertGreater(s1["auth_epoch"], 0)
        # Logout all while s1 is waiting -> monitor MUST fence BEFORE _fetch_profiles_safe
        mgr.logout(all_accounts=True)
        after_logout_fetches = fetch_calls
        block.set()
        time.sleep(0.15)
        self.assertEqual(fetch_calls, after_logout_fetches)
        s1_after = mgr.get_status(s1["session_id"])
        self.assertEqual(s1_after["state"], "CANCELLED")
        self.assertTrue(s1_after["stale_epoch"])

        # Re-login succeeds with c1:u1 valid and c2:u2 expired -> only c1:u1 removed from revoked_profiles
        mgr2 = DingTalkLoginManager(
            self.bin_mgr,
            runner,
            popen_factory=lambda _c, **_kw: _FakePopen([], exit_code=0),
            register_atexit=False,
        )
        s2 = mgr2.start_login(mode="device")
        for _ in range(30):
            if s2["state"] == "AUTHENTICATED":
                break
            time.sleep(0.05)
            s2 = mgr2.get_status(s2["session_id"])
        self.assertEqual(s2["state"], "AUTHENTICATED")
        disk = read_auth_state(self.bin_mgr.dws_cfg_dir)
        self.assertEqual(disk["state"], "ACTIVE")
        self.assertNotIn("c1:u1", disk["revoked_profiles"])
        self.assertIn("c2:u2", disk["revoked_profiles"])
        mgr.shutdown()
        mgr2.shutdown()

    @unittest.skipIf(os.name == "nt", "POSIX os.killpg/getpgrp semantics")
    def test_terminate_pid_group_refuses_self_and_init(self) -> None:
        with mock.patch("os.killpg") as killpg_mock, mock.patch("os.kill") as kill_mock:
            _terminate_pid_group(None, None)
            _terminate_pid_group(0, 0)
            _terminate_pid_group(1, 1)
            _terminate_pid_group(os.getpid(), os.getpgrp())
            killpg_mock.assert_not_called()
            kill_mock.assert_not_called()

    def test_cancel_login_clears_persisted_pid_and_pgid(self) -> None:
        block = threading.Event()
        runner = DwsReadOnlyRunner(
            self.bin_mgr,
            subprocess_run=lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout='{"profiles":[]}', stderr=""),
        )
        mgr = DingTalkLoginManager(
            self.bin_mgr,
            runner,
            popen_factory=lambda _c, **_kw: _FakePopen(
                [json.dumps({"verification_uri": "https://login.dingtalk.com/d?c=1", "user_code": "CL12-3456"})],
                block_event=block,
            ),
            register_atexit=False,
        )
        with mock.patch("wiki_context.dws_client._terminate_process_group"), mock.patch(
            "wiki_context.dws_client._terminate_pid_group"
        ):
            st = mgr.start_login(mode="device")
            disk_during = read_auth_state(self.bin_mgr.dws_cfg_dir)
            self.assertEqual(disk_during["state"], "LOGIN_IN_PROGRESS")
            self.assertIsNotNone(disk_during["active_pid"])
            mgr.cancel_login(st["session_id"])
            disk_after = read_auth_state(self.bin_mgr.dws_cfg_dir)
            self.assertIsNone(disk_after["active_pid"])
            self.assertIsNone(disk_after["active_pgid"])
            self.assertEqual(disk_after["state"], "ACTIVE")
        block.set()


if __name__ == "__main__":
    unittest.main()
