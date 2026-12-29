"""Tests for remote Web Console username/password auth, first-login forced password
change, signed cookie persistence, rate limiting, legacy Bearer token compatibility,
and `wctx admin` CLI subcommands.
"""

from __future__ import annotations

import hashlib
import json
import re
import stat
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from wiki_context.cli import main as cli_main
from wiki_context.console import ConsoleState, create_console_server


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TestAdminAuth(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg_dir = self.root / "cfg"
        self.fake_home = self.root / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self.vault = self.root / "vault"
        self.vault.mkdir(parents=True, exist_ok=True)
        (self.vault / "vault.json").write_text(
            json.dumps({"name": "TestKB", "layout": "en"}, ensure_ascii=False),
            encoding="utf-8",
        )
        (self.vault / "sources").mkdir(exist_ok=True)
        (self.vault / "wiki").mkdir(exist_ok=True)
        self._no_redir = urllib.request.build_opener(_NoRedirect)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _start_server(self) -> tuple[ConsoleState, object, str]:
        state = ConsoleState(
            config_dir=self.cfg_dir,
            extra_vault_specs={"kb": self.vault},
            client_home=self.fake_home,
            enable_watcher=False,
        )
        srv = create_console_server(
            state,
            host="127.0.0.1",
            port=0,
            allow_remote_admin=True,
        )
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return state, srv, f"http://127.0.0.1:{port}"

    def _req(
        self,
        base: str,
        path: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], str]:
        r = urllib.request.Request(base + path, data=data, headers=headers or {}, method=method)
        try:
            with self._no_redir.open(r, timeout=5) as resp:
                return (
                    resp.status,
                    {k.lower(): v for k, v in resp.headers.items()},
                    resp.read().decode("utf-8"),
                )
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8")
            hdrs = {k.lower(): v for k, v in e.headers.items()}
            code = e.code
            e.close()
            return code, hdrs, body

    def test_full_password_login_first_change_restart_logout_and_cli(self) -> None:
        state, srv, base = self._start_server()
        try:
            # 1. Default admin_auth.json initialized with 0600 and no plaintext password
            auth_file = self.cfg_dir / "admin_auth.json"
            self.assertTrue(auth_file.is_file())
            self.assertEqual(stat.S_IMODE(auth_file.stat().st_mode), 0o600)
            raw_auth = auth_file.read_text(encoding="utf-8")
            self.assertNotIn('"1234"', raw_auth)
            auth_doc = json.loads(raw_auth)
            self.assertEqual(auth_doc["username"], "root")
            self.assertTrue(auth_doc["must_change_password"])

            # 2. Loopback stays passwordless with remoteAuthMode: false
            st_local, _, html_local = self._req(base, "/")
            self.assertEqual(st_local, 200)
            self.assertIn('"remoteAuthMode": false', html_local)

            # 3. Remote unauthenticated GET / renders login page with default hint; API returns 401
            st_login_pg, _, html_login = self._req(base, "/", headers={"X-Real-IP": "10.10.10.61"})
            self.assertEqual(st_login_pg, 200)
            self.assertIn('name="username"', html_login)
            self.assertIn('name="password"', html_login)
            self.assertIn("1234", html_login)
            self.assertNotIn("csrfToken", html_login)

            for ep in ("/api/overview", "/api/bootstrap"):
                st_u, _, _ = self._req(base, ep, headers={"X-Real-IP": "10.10.10.61"})
                self.assertEqual(st_u, 401, ep)

            # 4. 5 consecutive wrong passwords trigger 429 lockout; other IP is unaffected
            bad_body = json.dumps({"username": "root", "password": "wrong"}).encode("utf-8")
            for attempt in range(4):
                st_b, _, _ = self._req(
                    base,
                    "/auth/login",
                    method="POST",
                    data=bad_body,
                    headers={"Content-Type": "application/json", "X-Real-IP": "10.10.10.62"},
                )
                self.assertEqual(st_b, 401, f"attempt {attempt + 1}")
            st_lock, hdr_lock, _ = self._req(
                base,
                "/auth/login",
                method="POST",
                data=bad_body,
                headers={"Content-Type": "application/json", "X-Real-IP": "10.10.10.62"},
            )
            self.assertEqual(st_lock, 429)
            self.assertIn("retry-after", hdr_lock)
            st_still, _, _ = self._req(
                base,
                "/auth/login",
                method="POST",
                data=json.dumps({"username": "root", "password": "1234"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Real-IP": "10.10.10.62"},
            )
            self.assertEqual(st_still, 429)

            # 5. Default root / 1234 login from another IP enters must_change_password session
            st_ok, hdr_ok, body_ok = self._req(
                base,
                "/auth/login",
                method="POST",
                data=json.dumps({"username": "root", "password": "1234"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Real-IP": "10.10.10.63"},
            )
            self.assertEqual(st_ok, 200)
            self.assertTrue(json.loads(body_ok)["must_change_password"])
            set_cookie = hdr_ok.get("set-cookie", "")
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("wctx_console_session=p.", set_cookie)
            mcp_cookie = set_cookie.split(";", 1)[0]

            # 5a. Forced password-change gate blocks GET / and GET /pair without leaking csrfToken
            for pg in ("/", "/pair"):
                st_pg, _, html_pg = self._req(base, pg, headers={"X-Real-IP": "10.10.10.63", "Cookie": mcp_cookie})
                self.assertEqual(st_pg, 200)
                self.assertIn("/auth/change-password", html_pg)
                self.assertNotIn("csrfToken", html_pg)
            m_fcsrf = re.search(r'name="form_csrf"\s+value="([^"]+)"', html_pg)
            self.assertIsNotNone(m_fcsrf)
            assert m_fcsrf is not None
            form_csrf = m_fcsrf.group(1)

            # 5b. All management APIs reject must_change_password session with 403 PASSWORD_CHANGE_REQUIRED
            for ep, mth, payload in (
                ("/api/overview", "GET", None),
                ("/api/bootstrap", "GET", None),
                ("/api/tokens/create", "POST", b'{"uid":"evil"}'),
            ):
                hdrs = {"X-Real-IP": "10.10.10.63", "Cookie": mcp_cookie}
                if payload is not None:
                    hdrs["Content-Type"] = "application/json"
                st_blk, _, txt_blk = self._req(base, ep, method=mth, data=payload, headers=hdrs)
                self.assertEqual(st_blk, 403, ep)
                self.assertEqual(json.loads(txt_blk).get("code"), "PASSWORD_CHANGE_REQUIRED")

            # 6. Validation on /auth/change-password
            def post_chg(fields: dict[str, str]) -> tuple[int, dict[str, str], str]:
                return self._req(
                    base,
                    "/auth/change-password",
                    method="POST",
                    data=urllib.parse.urlencode(fields).encode("utf-8"),
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "X-Real-IP": "10.10.10.63",
                        "Cookie": mcp_cookie,
                    },
                )

            self.assertEqual(
                post_chg({
                    "form_csrf": "bad_csrf",
                    "current_password": "1234",
                    "new_password": "WctxAdmin#2026",
                    "confirm_password": "WctxAdmin#2026",
                })[0],
                403,
            )
            self.assertEqual(
                post_chg({
                    "form_csrf": form_csrf,
                    "current_password": "nope",
                    "new_password": "WctxAdmin#2026",
                    "confirm_password": "WctxAdmin#2026",
                })[0],
                401,
            )
            for bad_new, bad_cfm in (("1234", "1234"), ("12345", "12345"), ("WctxAdmin#2026", "Mismatch#1")):
                self.assertEqual(
                    post_chg({
                        "form_csrf": form_csrf,
                        "current_password": "1234",
                        "new_password": bad_new,
                        "confirm_password": bad_cfm,
                    })[0],
                    400,
                )

            # 7. Valid password change issues 30-day cookie, invalidates old cookie, hides default hint
            st_chg, hdr_chg, _ = post_chg({
                "form_csrf": form_csrf,
                "current_password": "1234",
                "new_password": "WctxAdmin#2026",
                "confirm_password": "WctxAdmin#2026",
            })
            self.assertEqual(st_chg, 303)
            self.assertEqual(hdr_chg.get("location"), "/")
            full_cookie = hdr_chg["set-cookie"].split(";", 1)[0]
            self.assertIn("Max-Age=2592000", hdr_chg["set-cookie"])
            self.assertEqual(
                self._req(base, "/api/overview", headers={"X-Real-IP": "10.10.10.63", "Cookie": mcp_cookie})[0],
                401,
            )
            st_after, _, html_after = self._req(base, "/", headers={"X-Real-IP": "10.10.10.64"})
            self.assertEqual(st_after, 200)
            self.assertNotIn("初始密码", html_after)

            st_home, _, console_html = self._req(base, "/", headers={"X-Real-IP": "10.10.10.63", "Cookie": full_cookie})
            self.assertEqual(st_home, 200)
            self.assertIn('"remoteAuthMode": true', console_html)
            csrf = re.search(r'"csrfToken":\s*"([^"]+)"', console_html).group(1)  # type: ignore[union-attr]
            self.assertEqual(
                self._req(
                    base,
                    "/api/overview",
                    headers={"X-Real-IP": "10.10.10.63", "Cookie": full_cookie, "X-WCTX-CSRF": csrf},
                )[0],
                200,
            )

            # 8. Session cookie survives a full server restart
            srv.shutdown()
            srv.server_close()
            state.close()

            state, srv, base = self._start_server()
            st_r, _, html_r = self._req(base, "/", headers={"X-Real-IP": "10.10.10.63", "Cookie": full_cookie})
            self.assertEqual(st_r, 200)
            csrf_r = re.search(r'"csrfToken":\s*"([^"]+)"', html_r).group(1)  # type: ignore[union-attr]
            self.assertEqual(
                self._req(
                    base,
                    "/api/overview",
                    headers={"X-Real-IP": "10.10.10.63", "Cookie": full_cookie, "X-WCTX-CSRF": csrf_r},
                )[0],
                200,
            )

            # 9. Authenticated /api/auth/change-password refreshes current session & kicks other devices
            st_d2, hdr_d2, _ = self._req(
                base,
                "/auth/login",
                method="POST",
                data=json.dumps({"username": "root", "password": "WctxAdmin#2026"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Real-IP": "10.10.10.65"},
            )
            self.assertEqual(st_d2, 200)
            cookie_d2 = hdr_d2["set-cookie"].split(";", 1)[0]

            st_api_chg, hdr_api_chg, _ = self._req(
                base,
                "/api/auth/change-password",
                method="POST",
                data=json.dumps({
                    "current_password": "WctxAdmin#2026",
                    "new_password": "NewPassword#99",
                    "confirm_password": "NewPassword#99",
                }).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "X-Real-IP": "10.10.10.63",
                    "Cookie": full_cookie,
                    "X-WCTX-CSRF": csrf_r,
                },
            )
            self.assertEqual(st_api_chg, 200)
            refreshed_cookie = hdr_api_chg["set-cookie"].split(";", 1)[0]
            self.assertEqual(
                self._req(
                    base,
                    "/api/overview",
                    headers={"X-Real-IP": "10.10.10.63", "Cookie": refreshed_cookie, "X-WCTX-CSRF": csrf_r},
                )[0],
                200,
            )
            self.assertEqual(
                self._req(
                    base,
                    "/api/overview",
                    headers={"X-Real-IP": "10.10.10.65", "Cookie": cookie_d2, "X-WCTX-CSRF": csrf_r},
                )[0],
                401,
            )

            # 10. POST /auth/logout revokes jti and clears cookie
            st_lo, hdr_lo, _ = self._req(
                base,
                "/auth/logout",
                method="POST",
                headers={"Accept": "application/json", "X-Real-IP": "10.10.10.63", "Cookie": refreshed_cookie},
            )
            self.assertEqual(st_lo, 200)
            self.assertIn("Max-Age=0", hdr_lo.get("set-cookie", ""))
            self.assertEqual(
                self._req(
                    base,
                    "/api/overview",
                    headers={"X-Real-IP": "10.10.10.63", "Cookie": refreshed_cookie, "X-WCTX-CSRF": csrf_r},
                )[0],
                401,
            )

            # 11. CLI `wctx admin` status / set-password / reset-password hot-reload in running server
            self.assertEqual(cli_main(["admin", "status", "--config-dir", str(self.cfg_dir), "--json"]), 0)
            self.assertEqual(
                cli_main(["admin", "set-password", "--config-dir", str(self.cfg_dir), "--password", "CliPass#2026"]),
                0,
            )
            self.assertTrue(state.admin_auth.authenticate("root", "CliPass#2026")[0])
            self.assertFalse(state.admin_auth.is_must_change_password())

            st_cl, hdr_cl, _ = self._req(
                base,
                "/auth/login",
                method="POST",
                data=json.dumps({"username": "root", "password": "CliPass#2026"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Real-IP": "10.10.10.66"},
            )
            self.assertEqual(st_cl, 200)
            cli_cookie = hdr_cl["set-cookie"].split(";", 1)[0]
            self.assertEqual(cli_main(["admin", "reset-password", "--config-dir", str(self.cfg_dir)]), 0)
            self.assertEqual(
                self._req(base, "/api/overview", headers={"X-Real-IP": "10.10.10.66", "Cookie": cli_cookie})[0],
                401,
            )
            self.assertEqual(state.admin_auth.authenticate("root", "1234"), (True, True, "root"))
        finally:
            srv.shutdown()
            srv.server_close()
            state.close()

    def test_legacy_bearer_admin_token_login_and_revocation(self) -> None:
        state, srv, base = self._start_server()
        try:
            adm = state.create_token(uid="owner", label="owner", groups=["all"], allowed_vaults=["*"])
            reader = state.create_token(uid="rd1", label="reader", groups=["reader"], allowed_vaults=["kb"])

            # Legacy groups=["admin"] token also accepted
            tok_path = self.cfg_dir / "tokens.json"
            tok_doc = json.loads(tok_path.read_text(encoding="utf-8"))
            legacy_raw = "wctx_legacy_admin_test_token_123456"
            tok_doc["tokens"].append({
                "id": "tok_legacy_adm",
                "label": "legacy-admin",
                "uid": "legacy-owner",
                "token_sha256": hashlib.sha256(legacy_raw.encode("utf-8")).hexdigest(),
                "token_preview": "wctx_...3456",
                "groups": ["admin"],
                "allowed_vaults": ["*"],
                "disabled": False,
            })
            tok_path.write_text(json.dumps(tok_doc, ensure_ascii=False), encoding="utf-8")

            # Reader token rejected
            st_rd, _, _ = self._req(
                base,
                "/auth/login",
                method="POST",
                data=json.dumps({"token": reader["token"]}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Real-IP": "10.10.10.71"},
            )
            self.assertEqual(st_rd, 401)

            # Legacy admin token accepted
            st_leg, hdr_leg, _ = self._req(
                base,
                "/auth/login",
                method="POST",
                data=json.dumps({"token": legacy_raw}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Real-IP": "10.10.10.72"},
            )
            self.assertEqual(st_leg, 200)
            self.assertIn("wctx_console_session=", hdr_leg.get("set-cookie", ""))

            # Current "all" group token accepted -> unlocks console -> invalidated on revocation
            st_adm, hdr_adm, _ = self._req(
                base,
                "/auth/login",
                method="POST",
                data=json.dumps({"token": adm["token"]}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Real-IP": "10.10.10.73"},
            )
            self.assertEqual(st_adm, 200)
            tok_cookie = hdr_adm["set-cookie"].split(";", 1)[0]

            st_h, _, html = self._req(base, "/", headers={"X-Real-IP": "10.10.10.73", "Cookie": tok_cookie})
            self.assertEqual(st_h, 200)
            csrf = re.search(r'"csrfToken":\s*"([^"]+)"', html).group(1)  # type: ignore[union-attr]
            self.assertEqual(
                self._req(
                    base,
                    "/api/overview",
                    headers={"X-Real-IP": "10.10.10.73", "Cookie": tok_cookie, "X-WCTX-CSRF": csrf},
                )[0],
                200,
            )

            state.delete_token(adm["record"]["id"])
            self.assertEqual(
                self._req(
                    base,
                    "/api/overview",
                    headers={"X-Real-IP": "10.10.10.73", "Cookie": tok_cookie, "X-WCTX-CSRF": csrf},
                )[0],
                401,
            )
        finally:
            srv.shutdown()
            srv.server_close()
            state.close()


if __name__ == "__main__":
    unittest.main()
