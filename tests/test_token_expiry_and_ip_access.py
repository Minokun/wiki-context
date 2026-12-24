"""Tests for token expiration (`expires_at`), gateway client IP tracking, and global IP allow/block policy."""

from __future__ import annotations

import datetime as dt
import json
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.console import (  # noqa: E402
    ConsoleState,
    _parse_ifconfig_ipv4,
    _parse_ip_addr_ipv4,
    classify_host_ip,
    create_console_server,
    is_unusable_share_ip,
)
from wiki_context.gateway import (  # noqa: E402
    MultiVaultGateway,
    TokenRegistry,
    create_http_server,
    is_loopback_ip,
    is_token_expired,
    normalize_client_ip,
    normalize_expires_at,
)
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402
from wiki_context.telemetry import TelemetryStore  # noqa: E402


class TestTokenExpiryAndIpAccess(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg_dir = self.root / "cfg"
        self.home = self.root / "home"
        self.home.mkdir()
        self.vault_dir = self.root / "kb"
        init_vault(self.vault_dir, name="TestKB", layout="en")
        (self.vault_dir / "sources" / "guide.md").write_text(
            "# Connection Guide\nUse wctx remote add to connect.\n",
            encoding="utf-8",
        )
        sync_vault(self.vault_dir)

        self.state = ConsoleState(config_dir=self.cfg_dir, client_home=self.home, enable_watcher=False)
        self.state.onboard_and_register(
            path=str(self.vault_dir),
            vault_id="kb",
            name="TestKB",
            layout="en",
            auto_compile=False,
            storage_mode="in_place",
        )
        self.srv = create_console_server(self.state, host="127.0.0.1", port=0)
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

        with urllib.request.urlopen(f"{self.base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
        m = re.search(r'"csrfToken":\s*"([^"]+)"', html)
        assert m is not None
        self.csrf = m.group(1)

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.state.close()
        self._tmp.cleanup()

    def _api(self, path: str, body: dict | None = None) -> dict:
        hdrs = {"X-WCTX-CSRF": self.csrf}
        data = None
        method = "GET"
        if body is not None:
            method = "POST"
            hdrs["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(f"{self.base}{path}", data=data, headers=hdrs, method=method)
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _gw_req(
        self,
        path: str,
        *,
        token: str,
        body: dict | None = None,
        extra_headers: dict[str, str] | None = None,
        base: str | None = None,
    ) -> tuple[int, dict]:
        hdrs = {"Authorization": f"Bearer {token}"}
        if extra_headers:
            hdrs.update(extra_headers)
        data = None
        method = "GET"
        if body is not None:
            method = "POST"
            hdrs["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(f"{base or self.base}{path}", data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8")
            err.close()
            return err.code, json.loads(raw)

    def test_token_expiration_live_enforcement_and_editing(self) -> None:
        # Invalid timestamp format rejected
        with self.assertRaises(ValueError):
            normalize_expires_at("not-a-timestamp")
        with self.assertRaises(ValueError):
            self.state.create_token(uid="bad_exp", expires_at="invalid-date")

        # Token expiring in 1 second works immediately, then fails live without file mtime change
        soon_iso = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=1.2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        created = self._api(
            "/api/tokens/create",
            {
                "uid": "temp_user",
                "label": "Temp User",
                "groups": ["reader"],
                "allowed_vaults": ["kb"],
                "expires_at": soon_iso,
            },
        )
        tok = created["token"]
        tid = created["record"]["id"]
        expected_exp = normalize_expires_at(soon_iso)
        self.assertTrue(expected_exp.endswith("+08:00"))
        self.assertEqual(created["record"]["expires_at"], expected_exp)

        code, body = self._gw_req("/v1/whoami", token=tok)
        self.assertEqual(code, 200)
        self.assertEqual(body["uid"], "temp_user")

        time.sleep(1.5)
        code_exp, body_exp = self._gw_req("/v1/whoami", token=tok)
        self.assertEqual(code_exp, 401)
        self.assertIn("expired", body_exp["error"].lower())

        row = next(t for t in self.state.list_tokens_public() if t["id"] == tid)
        self.assertTrue(row["expired"])
        sim = self.state.simulate_acl(token_id=tid, vault_id="kb")
        self.assertFalse(sim["vault_allowed"])
        self.assertIn("过期", sim["reason"])
        self.assertEqual(self.state.get_lan_gateway_status()["active_token_count"], 0)

        # Extend expiration in-place, then clear back to permanent
        future_iso = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        upd = self._api("/api/tokens/update", {"id": tid, "expires_at": future_iso})
        self.assertTrue(upd["updated"])
        code_ok, _ = self._gw_req("/v1/whoami", token=tok)
        self.assertEqual(code_ok, 200)

        upd_perm = self._api("/api/tokens/update", {"id": tid, "expires_at": ""})
        self.assertTrue(upd_perm["updated"])
        row_perm = next(t for t in self.state.list_tokens_public() if t["id"] == tid)
        self.assertEqual(row_perm["expires_at"], "")
        self.assertFalse(row_perm["expired"])
        self.assertFalse(is_token_expired(""))

    def test_ip_normalization_and_forwarded_header_trust(self) -> None:
        self.assertEqual(normalize_client_ip("::ffff:192.168.10.25"), "192.168.10.25")
        self.assertEqual(normalize_client_ip("[::1]"), "::1")
        self.assertTrue(is_loopback_ip("127.0.0.1"))
        self.assertTrue(is_loopback_ip("::ffff:127.0.0.1"))
        self.assertFalse(is_loopback_ip("192.168.1.5"))

        # Direct peer is loopback (simulated local reverse proxy) -> X-Forwarded-For is honored
        created = self.state.create_token(uid="alice", groups=["reader"], allowed_vaults=["kb"])
        tok = created["token"]
        code, _ = self._gw_req(
            "/v1/context",
            token=tok,
            body={"question": "How to connect?", "vault": "kb"},
            extra_headers={"X-Forwarded-For": "203.0.113.42, 10.0.0.1"},
        )
        self.assertEqual(code, 200)
        self.state.telemetry.flush()

        logs = self.state.telemetry.list_invocations(limit=5)["items"]
        self.assertEqual(logs[0]["client_ip"], "203.0.113.42")

        # Direct non-loopback handler must NOT trust X-Forwarded-For
        class FakeRemoteHandler:
            client_address = ("198.51.100.9", 54321)
            headers = {"X-Forwarded-For": "1.2.3.4", "X-Real-IP": "5.6.7.8"}

        from wiki_context.gateway import GatewayRoutesMixin

        self.assertEqual(GatewayRoutesMixin._client_ip(FakeRemoteHandler()), "198.51.100.9")

    def test_global_ip_blocklist_allowlist_and_telemetry_tracking(self) -> None:
        created = self.state.create_token(uid="bob", groups=["reader"], allowed_vaults=["kb"])
        tok = created["token"]

        # Standalone gateway sharing the same tokens.json (tests cross-process hot reload)
        gw_reg = TokenRegistry(token_file=self.state.tokens_file)
        gw_tel = TelemetryStore(db_path=self.cfg_dir / "telemetry.sqlite", async_writer=False)
        gw = MultiVaultGateway({"kb": self.vault_dir}, tokens=gw_reg, telemetry=gw_tel)
        gw_srv = create_http_server(gw, host="127.0.0.1", port=0)
        gw_port = gw_srv.server_address[1]
        gw_thread = threading.Thread(target=gw_srv.serve_forever, daemon=True)
        gw_thread.start()
        gw_base = f"http://127.0.0.1:{gw_port}"

        try:
            # 1. Blocklist mode (default): remote IP allowed and recorded via both /mcp and /v1/context
            mcp_req = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "wiki_context", "arguments": {"question": "connection guide"}},
            }
            c1, _ = self._gw_req(
                "/mcp/kb",
                token=tok,
                body=mcp_req,
                extra_headers={"X-Real-IP": "192.168.50.10", "User-Agent": "Cursor/1.0"},
                base=gw_base,
            )
            self.assertEqual(c1, 200)

            ip_view = self._api("/api/network/ip-access")
            self.assertEqual(ip_view["policy"]["mode"], "blocklist")
            row_10 = next(c for c in ip_view["clients"] if c["ip"] == "192.168.50.10")
            self.assertEqual(row_10["effective_status"], "allowed")
            self.assertEqual(row_10["last_uid"], "bob")
            self.assertEqual(row_10["last_vault_id"], "kb")
            self.assertGreaterEqual(row_10["request_count"], 1)

            # 2. Block that IP via console API -> standalone gateway immediately returns 403
            self._api("/api/network/ip-access/action", {"ip": "192.168.50.10", "action": "block"})
            c2, b2 = self._gw_req(
                "/v1/whoami",
                token=tok,
                extra_headers={"X-Real-IP": "192.168.50.10"},
                base=gw_base,
            )
            self.assertEqual(c2, 403)
            self.assertIn("192.168.50.10", b2["error"])

            # CIDR block works as well
            self._api("/api/network/ip-access/action", {"ip": "10.20.0.0/16", "action": "block"})
            c3, _ = self._gw_req(
                "/v1/whoami",
                token=tok,
                extra_headers={"X-Real-IP": "10.20.30.40"},
                base=gw_base,
            )
            self.assertEqual(c3, 403)

            # Loopback cannot be blocked
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._api("/api/network/ip-access/action", {"ip": "127.0.0.1", "action": "block"})
            ctx.exception.close()
            self.assertEqual(ctx.exception.code, 400)

            # 3. Allowlist mode: unknown IP gets 403 pending and appears in ip-access list, then allow unblocks it
            self._api("/api/network/ip-access/policy", {"mode": "allowlist"})
            c4, b4 = self._gw_req(
                "/v1/whoami",
                token=tok,
                extra_headers={"X-Real-IP": "172.16.8.9"},
                base=gw_base,
            )
            self.assertEqual(c4, 403)
            self.assertIn("pending", b4["error"])

            ip_view2 = self._api("/api/network/ip-access")
            row_pending = next(c for c in ip_view2["clients"] if c["ip"] == "172.16.8.9")
            self.assertEqual(row_pending["effective_status"], "pending")
            self.assertEqual(row_pending["last_uid"], "bob")
            self.assertEqual(row_pending["blocked_count"], 1)

            # Approve 172.16.8.9 -> immediately passes
            self._api("/api/network/ip-access/action", {"ip": "172.16.8.9", "action": "allow"})
            c5, _ = self._gw_req(
                "/v1/whoami",
                token=tok,
                extra_headers={"X-Real-IP": "172.16.8.9"},
                base=gw_base,
            )
            self.assertEqual(c5, 200)

            # Clearing invocation logs must NOT wipe ip_clients history
            self.state.telemetry.clear()
            ip_after_clear = self._api("/api/network/ip-access")["clients"]
            self.assertTrue(any(c["ip"] == "172.16.8.9" for c in ip_after_clear))

            # Clear specific IP history row
            del_res = self._api("/api/network/ip-access/action", {"ip": "172.16.8.9", "action": "clear_record"})
            self.assertTrue(del_res["deleted"])
            ip_after_del = self._api("/api/network/ip-access")["clients"]
            self.assertFalse(any(c["ip"] == "172.16.8.9" for c in ip_after_del))
        finally:
            gw_srv.shutdown()
            gw_srv.server_close()
            gw.close()
            gw_tel.close()

    def test_host_ip_enumeration_excludes_fake_tun_and_keeps_lan_tailscale_public(self) -> None:
        self.assertTrue(is_unusable_share_ip("198.18.0.1"))
        self.assertTrue(is_unusable_share_ip("198.19.12.34"))
        self.assertTrue(is_unusable_share_ip("127.0.0.1"))
        self.assertTrue(is_unusable_share_ip("169.254.1.5"))
        self.assertFalse(is_unusable_share_ip("10.10.20.230"))
        self.assertFalse(is_unusable_share_ip("100.82.130.80"))
        self.assertFalse(is_unusable_share_ip("47.92.10.20"))

        self.assertEqual(classify_host_ip("10.10.20.230", "en0"), "lan")
        self.assertEqual(classify_host_ip("192.168.1.8", "eth0"), "lan")
        self.assertEqual(classify_host_ip("100.82.130.80", "utun4"), "tailscale")
        self.assertEqual(classify_host_ip("47.92.10.20", "eth0"), "public")

        sample_ifconfig = """
lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
awdl0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet 169.254.10.2 netmask 0xffff0000
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet 10.10.20.230 netmask 0xfffffe00 broadcast 10.10.21.255
utun4: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1280
\tinet 100.82.130.80 --> 100.82.130.80 netmask 0xffffffff
utun7: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 9000
\tinet 198.18.0.1 --> 198.18.0.1 netmask 0xfffffffc
"""
        parsed_mac = [
            (iface, ip)
            for iface, ip in _parse_ifconfig_ipv4(sample_ifconfig)
            if not is_unusable_share_ip(ip)
        ]
        self.assertEqual(parsed_mac, [("en0", "10.10.20.230"), ("utun4", "100.82.130.80")])

        sample_ip_addr = """
1: lo    inet 127.0.0.1/8 scope host lo
2: eth0    inet 10.10.10.90/24 brd 10.10.10.255 scope global eth0
3: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0
4: tailscale0    inet 100.64.195.4/32 scope global tailscale0
5: tun0    inet 198.18.0.1/30 scope global tun0
"""
        parsed_linux = [
            (iface, ip)
            for iface, ip in _parse_ip_addr_ipv4(sample_ip_addr)
            if not is_unusable_share_ip(ip)
        ]
        self.assertEqual(parsed_linux, [("eth0", "10.10.10.90"), ("tailscale0", "100.64.195.4")])

        lan_status = self.state.get_lan_gateway_status()
        candidates = lan_status.get("endpoint_candidates") or []
        for cand in candidates:
            self.assertFalse(is_unusable_share_ip(cand["ip"]))
            self.assertTrue(cand["url"].startswith("http://"))
            self.assertIn(cand["kind"], {"lan", "tailscale", "public", "other"})
            self.assertTrue(cand["label"])


if __name__ == "__main__":
    unittest.main()
