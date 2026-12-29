"""Unit and HTTP integration tests for Web/DGX self-updater (src/wiki_context/updater.py)."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.console import ConsoleState, create_console_server  # noqa: E402
from wiki_context.updater import (  # noqa: E402
    DEFAULT_GITHUB_MIRRORS,
    WebUpdateManager,
    _apply_github_prefix,
    _github_mirror_prefixes,
    _wheel_candidate_urls,
    build_restart_argv,
    detect_install_environment,
    fetch_latest_release,
    is_newer_version,
    normalize_version,
    parse_semver,
)


def _make_dummy_wheel_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("wiki_context/__init__.py", '__version__ = "0.9.0"\n')
    return buf.getvalue()


class _MockReleaseServer:
    def __init__(
        self,
        *,
        latest_status: int = 200,
        latest_payload: dict | None = None,
        api_payload: dict | None = None,
        wheel_status: int = 200,
        wheel_bytes: bytes | None = None,
    ) -> None:
        self.latest_status = latest_status
        self.latest_payload = latest_payload or {
            "version": "0.9.0",
            "pub_date": "2026-12-20T00:00:00Z",
            "notes": "DGX Web auto-update release",
        }
        self.api_payload = api_payload or {
            "tag_name": "v0.9.1",
            "published_at": "2026-12-21T00:00:00Z",
            "body": "Fallback API release",
        }
        self.wheel_status = wheel_status
        self.wheel_bytes = wheel_bytes if wheel_bytes is not None else _make_dummy_wheel_bytes()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_HEAD(self) -> None:  # noqa: N802
                if self.path.endswith(".whl"):
                    self.send_response(outer.wheel_status)
                    if outer.wheel_status == 200:
                        self.send_header("Content-Length", str(len(outer.wheel_bytes)))
                    self.end_headers()
                    return
                self.send_response(404)
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/latest.json":
                    body = json.dumps(outer.latest_payload).encode("utf-8")
                    self.send_response(outer.latest_status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/api/releases/latest":
                    body = json.dumps(outer.api_payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.endswith(".whl"):
                    if outer.wheel_status != 200:
                        self.send_response(outer.wheel_status)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(outer.wheel_bytes)))
                    self.end_headers()
                    self.wfile.write(outer.wheel_bytes)
                    return
                self.send_response(404)
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3.0)


class TestVersionAndRestartHelpers(unittest.TestCase):
    def test_semver_normalization_and_comparison(self) -> None:
        self.assertEqual(normalize_version("v0.8.2"), "0.8.2")
        self.assertEqual(normalize_version("0.10.0-rc1"), "0.10.0-rc1")
        self.assertEqual(parse_semver("0.8.2"), (0, 8, 2, 1, ""))
        self.assertTrue(is_newer_version("0.8.3", "0.8.2"))
        self.assertTrue(is_newer_version("0.10.0", "0.9.9"))
        self.assertTrue(is_newer_version("0.8.3", "0.8.3-rc1"))
        self.assertFalse(is_newer_version("0.8.2", "0.8.2"))
        self.assertFalse(is_newer_version("0.8.1", "0.8.2"))

        for bad in ("", "latest", "0.8.3; rm -rf /", "../0.8.3", "0.8"):
            with self.assertRaises(ValueError):
                normalize_version(bad)

    def test_build_restart_argv_preserves_flags_and_vaults(self) -> None:
        argv = build_restart_argv(
            host="0.0.0.0",
            port=8765,
            config_dir="/home/dgx/.wiki-context",
            allow_remote_admin=True,
            watch_stdin_eof=True,
            extra_vault_specs={"kb1": Path("/data/kb1")},
        )
        self.assertEqual(
            argv,
            [
                "ui",
                "--host",
                "0.0.0.0",
                "--port",
                "8765",
                "--config-dir",
                "/home/dgx/.wiki-context",
                "--no-browser",
                "--allow-remote-admin",
                "--watch-stdin-eof",
                "--vault",
                f"kb1={Path('/data/kb1')}",
            ],
        )

    def test_github_mirror_prefixes_and_apply(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WCTX_GITHUB_MIRROR", None)
            self.assertEqual(_github_mirror_prefixes(), ["", *DEFAULT_GITHUB_MIRRORS])

        with mock.patch.dict(os.environ, {"WCTX_GITHUB_MIRROR": "https://mirror.example.com"}):
            self.assertEqual(_github_mirror_prefixes(), ["https://mirror.example.com/", ""])

        for disabled in ("none", "0", "false", "NONE"):
            with mock.patch.dict(os.environ, {"WCTX_GITHUB_MIRROR": disabled}):
                self.assertEqual(_github_mirror_prefixes(), [""])

        gh_url = "https://github.com/Minokun/wiki-context/releases/latest/download/latest.json"
        self.assertEqual(_apply_github_prefix(gh_url, ""), gh_url)
        self.assertEqual(_apply_github_prefix(gh_url, "https://gh-proxy.com/"), f"https://gh-proxy.com/{gh_url}")
        local_url = "http://127.0.0.1:8765/latest.json"
        self.assertEqual(_apply_github_prefix(local_url, "https://gh-proxy.com/"), local_url)
        api_url = "https://api.github.com/repos/Minokun/wiki-context/releases/latest"
        self.assertEqual(_apply_github_prefix(api_url, "https://gh-proxy.com/"), api_url)

    def test_wheel_candidate_urls_deduplicated_and_ordered(self) -> None:
        gh_wheel = "https://github.com/Minokun/wiki-context/releases/download/v0.9.0/wiki_context-0.9.0-py3-none-any.whl"
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WCTX_GITHUB_MIRROR", None)
            preferred = f"https://hk.gh-proxy.org/{gh_wheel}"
            cands = _wheel_candidate_urls(gh_wheel, preferred_url=preferred)
            self.assertEqual(cands[0], preferred)
            self.assertIn(gh_wheel, cands)
            self.assertEqual(len(cands), len(set(cands)))
            self.assertEqual(len(cands), 1 + len(DEFAULT_GITHUB_MIRRORS))

        local_wheel = "http://127.0.0.1:9999/v0.9.0/wiki_context-0.9.0-py3-none-any.whl"
        self.assertEqual(_wheel_candidate_urls(local_wheel, preferred_url=local_wheel), [local_wheel])


class TestEnvironmentDetection(unittest.TestCase):
    def test_disabled_and_sidecar_modes(self) -> None:
        with mock.patch.dict(os.environ, {"WCTX_DISABLE_WEB_UPDATE": "1"}):
            env = detect_install_environment()
            self.assertFalse(env["supported"])
            self.assertEqual(env["method"], "disabled")
            self.assertFalse(env["can_auto_install"])

        env_sidecar = detect_install_environment(sidecar=True)
        self.assertFalse(env_sidecar["supported"])
        self.assertEqual(env_sidecar["method"], "frozen")
        self.assertFalse(env_sidecar["can_auto_install"])

    def test_git_checkout_clean_vs_dirty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            pkg_file = repo / "src" / "wiki_context" / "updater.py"
            pkg_file.parent.mkdir(parents=True)
            pkg_file.write_text("# stub\n", encoding="utf-8")
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            env_clean = detect_install_environment(package_file=pkg_file, platform_os_name="posix")
            self.assertTrue(env_clean["supported"])
            self.assertEqual(env_clean["method"], "git")
            self.assertTrue(env_clean["can_auto_install"])
            self.assertTrue(env_clean["can_restart"])

            (repo / "dirty.txt").write_text("uncommitted", encoding="utf-8")
            env_dirty = detect_install_environment(package_file=pkg_file, platform_os_name="posix")
            self.assertTrue(env_dirty["supported"])
            self.assertEqual(env_dirty["method"], "git")
            self.assertFalse(env_dirty["can_auto_install"])
            self.assertIn("git pull --ff-only", env_dirty["manual_command"])

    def test_pip_uv_and_readonly_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            site_dir = Path(td) / "site-packages"
            pkg_file = site_dir / "wiki_context" / "updater.py"
            pkg_file.parent.mkdir(parents=True)
            pkg_file.write_text("# stub\n", encoding="utf-8")

            with (
                mock.patch("wiki_context.updater._probe_pip_available", return_value=True),
                mock.patch("wiki_context.updater._has_externally_managed", return_value=False),
            ):
                env_pip = detect_install_environment(
                    package_file=pkg_file,
                    executable="/opt/venv/bin/python3",
                    platform_os_name="posix",
                )
                self.assertTrue(env_pip["can_auto_install"])
                self.assertEqual(env_pip["installer_cmd"], ["/opt/venv/bin/python3", "-m", "pip", "install", "--upgrade"])

            with (
                mock.patch("wiki_context.updater._probe_pip_available", return_value=False),
                mock.patch("wiki_context.updater._has_externally_managed", return_value=False),
                mock.patch("wiki_context.updater.shutil.which", return_value="/usr/local/bin/uv"),
            ):
                env_uv = detect_install_environment(
                    package_file=pkg_file,
                    executable="/home/dgx/.local/share/uv/tools/wiki-context/bin/python",
                    platform_os_name="posix",
                )
                self.assertEqual(env_uv["method"], "uv_tool")
                self.assertTrue(env_uv["can_auto_install"])
                self.assertEqual(
                    env_uv["installer_cmd"],
                    [
                        "/usr/local/bin/uv",
                        "pip",
                        "install",
                        "--python",
                        "/home/dgx/.local/share/uv/tools/wiki-context/bin/python",
                        "--upgrade",
                    ],
                )

            with (
                mock.patch("wiki_context.updater._has_externally_managed", return_value=True),
            ):
                env_ro = detect_install_environment(
                    package_file=pkg_file,
                    executable="/usr/bin/python3",
                    platform_os_name="posix",
                )
                self.assertEqual(env_ro["method"], "readonly")
                self.assertFalse(env_ro["can_auto_install"])
                self.assertTrue(bool(env_ro["manual_command"]))


class TestReleaseFetchAndManager(unittest.TestCase):
    def setUp(self) -> None:
        self._servers: list[_MockReleaseServer] = []

    def tearDown(self) -> None:
        for s in self._servers:
            s.close()

    def _spawn_server(self, **kwargs) -> _MockReleaseServer:
        srv = _MockReleaseServer(**kwargs)
        self._servers.append(srv)
        return srv

    def test_fetch_latest_json_and_api_fallback(self) -> None:
        srv_ok = self._spawn_server()
        rel = fetch_latest_release(
            latest_json_url=f"{srv_ok.base_url}/latest.json",
            release_api_url=f"{srv_ok.base_url}/api/releases/latest",
            wheel_url_template=f"{srv_ok.base_url}/v{{version}}/wiki_context-{{version}}-py3-none-any.whl",
        )
        self.assertEqual(rel["version"], "0.9.0")
        self.assertTrue(rel["wheel_url"].endswith("wiki_context-0.9.0-py3-none-any.whl"))
        self.assertGreater(rel["wheel_size"], 0)

        srv_fb = self._spawn_server(latest_status=500, wheel_status=404)
        rel_fb = fetch_latest_release(
            latest_json_url=f"{srv_fb.base_url}/latest.json",
            release_api_url=f"{srv_fb.base_url}/api/releases/latest",
            wheel_url_template=f"{srv_fb.base_url}/v{{version}}/wiki_context-{{version}}-py3-none-any.whl",
        )
        self.assertEqual(rel_fb["version"], "0.9.1")
        self.assertEqual(rel_fb["wheel_url"], "")

    def test_manager_wheel_install_restarting_and_duplicate_409(self) -> None:
        srv = self._spawn_server()
        restart_event = threading.Event()
        gate = threading.Event()
        captured_cmds: list[list[str]] = []

        def fake_env(*, sidecar: bool = False):
            return {
                "supported": True,
                "method": "venv",
                "can_auto_install": True,
                "can_restart": True,
                "reason": "",
                "manual_command": "",
                "repo_root": "",
                "installer_cmd": ["/opt/venv/bin/python3", "-m", "pip", "install", "--upgrade"],
            }

        def fake_run(cmd, **kwargs):
            captured_cmds.append(list(cmd))
            gate.wait(timeout=2.0)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        mgr = WebUpdateManager(
            current_version="0.8.2",
            on_request_restart=restart_event.set,
            latest_json_url=f"{srv.base_url}/latest.json",
            release_api_url=f"{srv.base_url}/api/releases/latest",
            wheel_url_template=f"{srv.base_url}/v{{version}}/wiki_context-{{version}}-py3-none-any.whl",
            restart_delay_sec=0.05,
            env_detector=fake_env,
        )
        chk = mgr.check(force=True)
        self.assertTrue(chk["available"])
        self.assertEqual(chk["latest_version"], "0.9.0")
        self.assertTrue(chk["wheel_available"])

        with mock.patch("wiki_context.updater.subprocess.run", side_effect=fake_run):
            code1, payload1 = mgr.start_install(target_version="0.9.0")
            self.assertEqual(code1, 202)
            self.assertTrue(payload1["ok"])

            code2, _ = mgr.start_install(target_version="0.9.0")
            self.assertEqual(code2, 409)

            gate.set()
            mgr.join(timeout=5.0)

        self.assertTrue(restart_event.is_set())
        self.assertEqual(mgr.get_status()["phase"], "restarting")
        self.assertEqual(len(captured_cmds), 1)
        self.assertTrue(captured_cmds[0][-1].endswith("wiki_context-0.9.0-py3-none-any.whl"))

    def test_manager_installer_failure_and_manual_restart_on_windows(self) -> None:
        srv = self._spawn_server()
        restart_called = threading.Event()

        def fake_env_posix(*, sidecar: bool = False):
            return {
                "supported": True,
                "method": "pip",
                "can_auto_install": True,
                "can_restart": True,
                "reason": "",
                "manual_command": "",
                "repo_root": "",
                "installer_cmd": ["/usr/bin/python3", "-m", "pip", "install", "--upgrade"],
            }

        mgr_fail = WebUpdateManager(
            current_version="0.8.2",
            on_request_restart=restart_called.set,
            latest_json_url=f"{srv.base_url}/latest.json",
            release_api_url=f"{srv.base_url}/api/releases/latest",
            wheel_url_template=f"{srv.base_url}/v{{version}}/wiki_context-{{version}}-py3-none-any.whl",
            restart_delay_sec=0.0,
            env_detector=fake_env_posix,
        )
        with mock.patch(
            "wiki_context.updater.subprocess.run",
            return_value=subprocess.CompletedProcess(["pip"], 1, stdout="", stderr="Permission denied"),
        ):
            code, _ = mgr_fail.start_install(target_version="0.9.0")
            self.assertEqual(code, 202)
            mgr_fail.join(timeout=5.0)
        self.assertFalse(restart_called.is_set())
        self.assertEqual(mgr_fail.get_status()["phase"], "failed")
        self.assertIn("Permission denied", mgr_fail.get_status()["error"])

        def fake_env_win(*, sidecar: bool = False):
            return {
                "supported": True,
                "method": "pip",
                "can_auto_install": True,
                "can_restart": False,
                "reason": "",
                "manual_command": "",
                "repo_root": "",
                "installer_cmd": ["python.exe", "-m", "pip", "install", "--upgrade"],
            }

        mgr_win = WebUpdateManager(
            current_version="0.8.2",
            on_request_restart=restart_called.set,
            latest_json_url=f"{srv.base_url}/latest.json",
            release_api_url=f"{srv.base_url}/api/releases/latest",
            wheel_url_template=f"{srv.base_url}/v{{version}}/wiki_context-{{version}}-py3-none-any.whl",
            restart_delay_sec=0.0,
            env_detector=fake_env_win,
        )
        with mock.patch(
            "wiki_context.updater.subprocess.run",
            return_value=subprocess.CompletedProcess(["pip"], 0, stdout="ok", stderr=""),
        ):
            code, _ = mgr_win.start_install(target_version="0.9.0")
            self.assertEqual(code, 202)
            mgr_win.join(timeout=5.0)
        self.assertFalse(restart_called.is_set())
        self.assertEqual(mgr_win.get_status()["phase"], "installed_restart_required")

    def test_manager_wheel_download_failover_across_mirrors(self) -> None:
        good_wheel = _make_dummy_wheel_bytes()
        srv_corrupt = self._spawn_server(wheel_status=200, wheel_bytes=b"not-a-zip")
        srv_good = self._spawn_server(wheel_status=200, wheel_bytes=good_wheel)
        restart_event = threading.Event()
        captured_cmds: list[list[str]] = []
        attempted_urls: list[str] = []

        bad_url_1 = "https://mirror1.invalid/wiki_context-0.9.0-py3-none-any.whl"
        bad_url_2 = f"{srv_corrupt.base_url}/v0.9.0/wiki_context-0.9.0-py3-none-any.whl"
        good_url = f"{srv_good.base_url}/v0.9.0/wiki_context-0.9.0-py3-none-any.whl"
        gh_tpl = "https://github.com/Minokun/wiki-context/releases/download/v{version}/wiki_context-{version}-py3-none-any.whl"

        def fake_env(*, sidecar: bool = False):
            return {
                "supported": True,
                "method": "venv",
                "can_auto_install": True,
                "can_restart": True,
                "reason": "",
                "manual_command": "",
                "repo_root": "",
                "installer_cmd": ["/opt/venv/bin/python3", "-m", "pip", "install", "--upgrade"],
            }

        def fake_run(cmd, **kwargs):
            captured_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        mgr = WebUpdateManager(
            current_version="0.8.3",
            on_request_restart=restart_event.set,
            latest_json_url=f"{srv_good.base_url}/latest.json",
            release_api_url=f"{srv_good.base_url}/api/releases/latest",
            wheel_url_template=gh_tpl,
            restart_delay_sec=0.0,
            env_detector=fake_env,
        )
        # Seed cached release pointing to bad_url_1 first.
        mgr._cached_release = {
            "version": "0.9.0",
            "date": "2026-12-22T00:00:00Z",
            "notes": "",
            "wheel_url": bad_url_1,
            "wheel_size": len(good_wheel),
            "mirror_prefix": "",
        }
        mgr._cached_at = 1e18

        orig_download = mgr._download_wheel

        def spy_download(url, dest_dir, version, *, timeout=20.0):
            attempted_urls.append(url)
            if url == bad_url_1:
                raise TimeoutError("The read operation timed out")
            return orig_download(url, dest_dir, version, timeout=timeout)

        with (
            mock.patch(
                "wiki_context.updater._wheel_candidate_urls",
                return_value=[bad_url_1, bad_url_2, good_url],
            ),
            mock.patch.object(mgr, "_download_wheel", side_effect=spy_download),
            mock.patch("wiki_context.updater.subprocess.run", side_effect=fake_run),
        ):
            code, payload = mgr.start_install(target_version="0.9.0")
            self.assertEqual(code, 202)
            self.assertTrue(payload["ok"])
            mgr.join(timeout=5.0)

        self.assertEqual(attempted_urls, [bad_url_1, bad_url_2, good_url])
        self.assertTrue(restart_event.is_set())
        self.assertEqual(mgr.get_status()["phase"], "restarting")
        self.assertEqual(len(captured_cmds), 1)
        self.assertTrue(captured_cmds[0][-1].endswith("wiki_context-0.9.0-py3-none-any.whl"))

    def test_manager_wheel_download_all_mirrors_fail(self) -> None:
        restart_event = threading.Event()
        gh_tpl = "https://github.com/Minokun/wiki-context/releases/download/v{version}/wiki_context-{version}-py3-none-any.whl"

        mgr = WebUpdateManager(
            current_version="0.8.3",
            on_request_restart=restart_event.set,
            wheel_url_template=gh_tpl,
            restart_delay_sec=0.0,
            env_detector=lambda **_: {
                "supported": True,
                "method": "venv",
                "can_auto_install": True,
                "can_restart": True,
                "reason": "",
                "manual_command": "",
                "repo_root": "",
                "installer_cmd": ["/opt/venv/bin/python3", "-m", "pip", "install", "--upgrade"],
            },
        )
        mgr._cached_release = {
            "version": "0.9.0",
            "date": "2026-12-22T00:00:00Z",
            "notes": "",
            "wheel_url": "https://mirror1.invalid/a.whl",
            "wheel_size": 100,
            "mirror_prefix": "",
        }
        mgr._cached_at = 1e18

        with (
            mock.patch(
                "wiki_context.updater._wheel_candidate_urls",
                return_value=["https://mirror1.invalid/a.whl", "https://mirror2.invalid/b.whl"],
            ),
            mock.patch.object(mgr, "_download_wheel", side_effect=TimeoutError("timed out")),
        ):
            code, _ = mgr.start_install(target_version="0.9.0")
            self.assertEqual(code, 202)
            mgr.join(timeout=5.0)

        self.assertFalse(restart_event.is_set())
        st = mgr.get_status()
        self.assertEqual(st["phase"], "failed")
        self.assertIn("安装包下载失败", st["error"])


class TestConsoleUpdateRoutes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg_dir = Path(self._tmp.name) / "wctx-home"
        self.rel_srv = _MockReleaseServer()
        self.state = ConsoleState(config_dir=self.cfg_dir)
        self.restart_event = threading.Event()
        self.updater = WebUpdateManager(
            current_version="0.8.2",
            on_request_restart=self.restart_event.set,
            latest_json_url=f"{self.rel_srv.base_url}/latest.json",
            release_api_url=f"{self.rel_srv.base_url}/api/releases/latest",
            wheel_url_template=f"{self.rel_srv.base_url}/v{{version}}/wiki_context-{{version}}-py3-none-any.whl",
            restart_delay_sec=0.05,
            env_detector=lambda **_: {
                "supported": True,
                "method": "venv",
                "can_auto_install": True,
                "can_restart": True,
                "reason": "",
                "manual_command": "",
                "repo_root": "",
                "installer_cmd": ["/opt/venv/bin/python3", "-m", "pip", "install", "--upgrade"],
            },
        )
        self.srv = create_console_server(
            self.state,
            host="127.0.0.1",
            port=0,
            allow_remote_admin=True,
            updater=self.updater,
        )
        self.port = self.srv.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.updater.join(timeout=5.0)
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=3.0)
        self.state.close()
        self.rel_srv.close()
        self._tmp.cleanup()

    def _get_csrf(self) -> str:
        with urllib.request.urlopen(f"{self.base_url}/api/bootstrap", timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return str(data["csrfToken"])

    def test_update_endpoints_require_csrf_and_handle_lifecycle(self) -> None:
        # Missing CSRF must be rejected
        req_no_csrf = urllib.request.Request(f"{self.base_url}/api/update/check", method="GET")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req_no_csrf, timeout=5)
        with ctx.exception:
            self.assertEqual(ctx.exception.code, 403)

        csrf = self._get_csrf()
        headers = {"X-WCTX-CSRF": csrf}

        req_chk = urllib.request.Request(f"{self.base_url}/api/update/check?force=1", headers=headers, method="GET")
        with urllib.request.urlopen(req_chk, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            chk = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(chk["available"])
        self.assertEqual(chk["latest_version"], "0.9.0")

        gate = threading.Event()

        def fake_run(cmd, **kwargs):
            gate.wait(timeout=2.0)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        with mock.patch("wiki_context.updater.subprocess.run", side_effect=fake_run):
            req_inst = urllib.request.Request(
                f"{self.base_url}/api/update/install",
                data=json.dumps({"version": "0.9.0"}).encode("utf-8"),
                headers={**headers, "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_inst, timeout=5) as resp:
                self.assertEqual(resp.status, 202)

            req_dup = urllib.request.Request(
                f"{self.base_url}/api/update/install",
                data=json.dumps({"version": "0.9.0"}).encode("utf-8"),
                headers={**headers, "Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_dup:
                urllib.request.urlopen(req_dup, timeout=5)
            with ctx_dup.exception:
                self.assertEqual(ctx_dup.exception.code, 409)

            req_stat = urllib.request.Request(f"{self.base_url}/api/update/status", headers=headers, method="GET")
            with urllib.request.urlopen(req_stat, timeout=5) as resp:
                st = json.loads(resp.read().decode("utf-8"))
            self.assertIn(st["phase"], {"downloading", "installing"})

            gate.set()
            self.updater.join(timeout=5.0)

        self.assertTrue(self.restart_event.is_set())
        self.assertEqual(self.updater.get_status()["phase"], "restarting")


if __name__ == "__main__":
    unittest.main()
