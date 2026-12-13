"""Tests for LAN device 6-digit pairing approval and /v1/memory/{recall,save} endpoints."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.compiler import compile_vault
from wiki_context.console import ConsoleState
from wiki_context.discovery import DevicePairRequestManager
from wiki_context.gateway import create_http_server


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        finally:
            exc.close()
        try:
            parsed = json.loads(body)
        except Exception:
            parsed = {"raw": body}
        return exc.code, parsed


def _setup_console_with_vault(tmp_path: Path):
    vault_dir = tmp_path / "notes_vault"
    (vault_dir / "docs").mkdir(parents=True, exist_ok=True)
    (vault_dir / "docs" / "s31.md").write_text(
        "# S31 Hardware\n\nS31 uses ES8389 ADC and ZTS6011E microphones.\n",
        encoding="utf-8",
    )
    compile_vault(vault_dir)

    cfg_dir = tmp_path / "cfg"
    st = ConsoleState(
        config_dir=cfg_dir,
        extra_vault_specs={"notes": vault_dir},
    )
    srv = create_http_server(st.gateway, host="127.0.0.1", port=0, allow_zero_tokens=True)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return st, srv, f"http://127.0.0.1:{port}", cfg_dir


class DevicePairAndMemoryTest(unittest.TestCase):
    def test_01_six_digit_pairing_one_shot_token_delete_and_query_secret(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st, srv, base_url, _ = _setup_console_with_vault(Path(td))
            try:
                status, req_res = _http_json(
                    f"{base_url}/v1/pair/request",
                    method="POST",
                    payload={
                        "device_id": "eva_watch_s31d03868",
                        "device_name": "EVA S31",
                        "scopes": ["kb:context", "kb:ask", "memory:read", "memory:write"],
                    },
                )
                self.assertEqual(status, 201)
                req_id = req_res["request_id"]
                verify_code = req_res["verify_code"]
                poll_secret = req_res["poll_secret"]
                self.assertTrue(len(verify_code) == 6 and verify_code.isdigit())

                listed = st.list_device_pair_requests()
                self.assertEqual(len(listed["requests"]), 1)
                self.assertNotIn("poll_secret", listed["requests"][0])

                # Wrong poll_secret or query-string secret without header gets 403
                st_bad, _ = _http_json(
                    f"{base_url}/v1/pair/status/{req_id}",
                    headers={"X-Wctx-Poll-Secret": "wrong-secret"},
                )
                self.assertEqual(st_bad, 403)
                st_qs, _ = _http_json(f"{base_url}/v1/pair/status/{req_id}?poll_secret={poll_secret}")
                self.assertEqual(st_qs, 403)

                # Pending poll via header
                st_pend, pend_body = _http_json(
                    f"{base_url}/v1/pair/status/{req_id}",
                    headers={"X-Wctx-Poll-Secret": poll_secret},
                )
                self.assertEqual(st_pend, 200)
                self.assertEqual(pend_body["status"], "pending")

                # Approve using 6-digit code
                app_res = st.approve_device_pair_request(
                    verify_code,
                    allowed_vaults=["notes"],
                    scopes=["kb:context", "kb:ask", "memory:read", "memory:write"],
                )
                self.assertTrue(app_res["ok"])

                # DELETE /v1/pair/status/<id> must NOT consume/deliver the token
                st_del, _ = _http_json(
                    f"{base_url}/v1/pair/status/{req_id}",
                    method="DELETE",
                    headers={"X-Wctx-Poll-Secret": poll_secret},
                )
                self.assertNotEqual(st_del, 200)

                # GET delivers token once
                st_ok, ok_body = _http_json(
                    f"{base_url}/v1/pair/status/{req_id}",
                    headers={"X-Wctx-Poll-Secret": poll_secret},
                )
                self.assertEqual(st_ok, 200)
                self.assertEqual(ok_body["status"], "approved")
                token = ok_body["token"]
                self.assertTrue(token.startswith("wctx_"))
                self.assertEqual(ok_body["allowed_vaults"], ["notes"])

                # Second poll scrubs raw token
                st_ok2, ok_body2 = _http_json(
                    f"{base_url}/v1/pair/status/{req_id}",
                    headers={"X-Wctx-Poll-Secret": poll_secret},
                )
                self.assertEqual(st_ok2, 200)
                self.assertEqual(ok_body2["token"], "")
                self.assertTrue(ok_body2["token_delivered"])

                # /v1/capabilities reflects memory & pairing
                cap_st, caps = _http_json(
                    f"{base_url}/v1/capabilities",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(cap_st, 200)
                self.assertTrue(caps["memory"]["read"])
                self.assertTrue(caps["memory"]["write"])
                self.assertTrue(caps["pairing"]["device_request"])

                # Rejection flow
                _, req2 = _http_json(
                    f"{base_url}/v1/pair/request",
                    method="POST",
                    payload={"device_id": "eva_2", "device_name": "EVA 2"},
                )
                self.assertTrue(st.reject_device_pair_request(req2["verify_code"])["ok"])
                st_rej, rej_body = _http_json(
                    f"{base_url}/v1/pair/status/{req2['request_id']}",
                    headers={"X-Wctx-Poll-Secret": req2["poll_secret"]},
                )
                self.assertEqual(st_rej, 200)
                self.assertEqual(rej_body["status"], "rejected")
            finally:
                srv.shutdown()
                srv.server_close()
                st.close()

    def test_02_memory_only_pairing_vault_validation_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st, srv, base_url, _ = _setup_console_with_vault(Path(td))
            try:
                # 1. Pure memory pairing with allowed_vaults=[] must succeed
                _, req1 = _http_json(
                    f"{base_url}/v1/pair/request",
                    method="POST",
                    payload={"device_id": "mem_only", "device_name": "MemOnly", "scopes": ["memory:read", "memory:write"]},
                )
                app_res = st.approve_device_pair_request(
                    req1["verify_code"],
                    allowed_vaults=[],
                    scopes=["memory:read", "memory:write"],
                )
                self.assertTrue(app_res["ok"])
                self.assertEqual(app_res["allowed_vaults"], [])

                _, poll_res = _http_json(
                    f"{base_url}/v1/pair/status/{req1['request_id']}",
                    headers={"X-Wctx-Poll-Secret": req1["poll_secret"]},
                )
                mem_tok = poll_res["token"]
                self.assertTrue(mem_tok.startswith("wctx_"))

                # Pure memory token cannot hit /v1/context or /v1/ask, can hit /v1/memory/*
                st_ctx, _ = _http_json(
                    f"{base_url}/v1/context",
                    method="POST",
                    headers={"Authorization": f"Bearer {mem_tok}"},
                    payload={"question": "ADC"},
                )
                self.assertEqual(st_ctx, 403)
                st_mem, _ = _http_json(
                    f"{base_url}/v1/memory/save",
                    method="POST",
                    headers={"Authorization": f"Bearer {mem_tok}"},
                    payload={"text": "只在记忆里存一句话"},
                )
                self.assertEqual(st_mem, 200)

                # 2. Wildcard "*" or non-existent vault ID must be rejected
                _, req2 = _http_json(
                    f"{base_url}/v1/pair/request",
                    method="POST",
                    payload={"device_id": "bad_vault", "device_name": "BadVault"},
                )
                with self.assertRaises(ValueError):
                    st.approve_device_pair_request(req2["verify_code"], allowed_vaults=["*"], scopes=["kb:ask"])
                with self.assertRaises(ValueError):
                    st.approve_device_pair_request(req2["verify_code"], allowed_vaults=["unknown-kb"], scopes=["kb:ask"])

                # 3. Orphan token rollback if pair_requests.approve fails
                before_count = len(st.list_tokens_public())
                with patch.object(st.pair_requests, "approve", side_effect=KeyError("expired mid-approve")):
                    with self.assertRaises(KeyError):
                        st.approve_device_pair_request(req2["verify_code"], allowed_vaults=["notes"], scopes=["kb:ask"])
                self.assertEqual(len(st.list_tokens_public()), before_count)
            finally:
                srv.shutdown()
                srv.server_close()
                st.close()

    def test_03_memory_endpoints_scopes_incognito_readonly_privacy_and_tags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st, srv, base_url, cfg_dir = _setup_console_with_vault(Path(td))
            try:
                ro_tok = st.create_token(
                    uid="dev-ro",
                    label="ReadOnly",
                    allowed_vaults=["notes"],
                    scopes=["kb:ask", "memory:read"],
                )["token"]
                rw_tok = st.create_token(
                    uid="dev-rw",
                    label="ReadWrite",
                    allowed_vaults=["notes"],
                    scopes=["kb:ask", "memory:read", "memory:write"],
                )["token"]

                st_ro, _ = _http_json(
                    f"{base_url}/v1/memory/save",
                    method="POST",
                    headers={"Authorization": f"Bearer {ro_tok}"},
                    payload={"text": "我喜欢美式咖啡"},
                )
                self.assertEqual(st_ro, 403)

                # Invalid non-list tags must return 400 rather than 500 or splitting chars
                st_bad_tags, bad_body = _http_json(
                    f"{base_url}/v1/memory/save",
                    method="POST",
                    headers={"Authorization": f"Bearer {rw_tok}"},
                    payload={"text": "测试标签类型", "tags": "coffee"},
                )
                self.assertEqual(st_bad_tags, 400)
                self.assertIn("tags", bad_body.get("error", ""))

                st_save, save_body = _http_json(
                    f"{base_url}/v1/memory/save",
                    method="POST",
                    headers={"Authorization": f"Bearer {rw_tok}"},
                    payload={"text": "书房路由器的默认信道是 36，别记私钥 0xAbCdEf0123456789AbCdEf0123456789AbCdEf01"},
                )
                self.assertEqual(st_save, 200)
                self.assertTrue(save_body["ok"])
                saved_id = save_body["id"]

                # Save a private project memory & configure private_projects in console.json
                eng = st.gateway.memory_engine
                priv_note, _ = eng.save("绝密私有项目密钥规划", kind="decision", scope="project", project="secret-proj")
                pub_note, _ = eng.save("公开项目常规说明 36", kind="fact", scope="project", project="open-proj")
                cjson = json.loads((cfg_dir / "console.json").read_text(encoding="utf-8"))
                cjson["private_projects"] = ["secret-proj"]
                (cfg_dir / "console.json").write_text(json.dumps(cjson), encoding="utf-8")

                # Recall finds public/global notes, skips private_projects, AND keeps access_count == 0
                st_rec, rec_body = _http_json(
                    f"{base_url}/v1/memory/recall",
                    method="POST",
                    headers={"Authorization": f"Bearer {ro_tok}"},
                    payload={"query": "书房路由器信道"},
                )
                self.assertEqual(st_rec, 200)
                self.assertGreaterEqual(rec_body["count"], 1)
                self.assertIn("36", rec_body["summary_speech"])
                self.assertIn("0xAbCdEf", rec_body["summary_speech"])
                self.assertNotIn("[REDACTED", rec_body["summary_speech"])

                st_priv, priv_body = _http_json(
                    f"{base_url}/v1/memory/recall",
                    method="POST",
                    headers={"Authorization": f"Bearer {ro_tok}"},
                    payload={"query": "绝密私有项目", "scope": "project"},
                )
                self.assertEqual(st_priv, 200)
                returned_ids = {item["id"] for item in priv_body["items"]}
                self.assertNotIn(priv_note.note_id, returned_ids)
                self.assertEqual(eng.get_note(saved_id).access_count, 0)
                self.assertEqual(eng.get_note(pub_note.note_id).access_count, 0)

                # Config-dir-scoped incognito file blocks /v1/memory/* even when global home is off
                inc_file = cfg_dir / "memory" / "incognito.json"
                inc_file.parent.mkdir(parents=True, exist_ok=True)
                inc_file.write_text(json.dumps({"enabled": True, "expires_at": "2099-01-01T00:00:00+00:00"}), encoding="utf-8")
                st_inc, inc_body = _http_json(
                    f"{base_url}/v1/memory/recall",
                    method="POST",
                    headers={"Authorization": f"Bearer {ro_tok}"},
                    payload={"query": "书房"},
                )
                self.assertEqual(st_inc, 403)
                self.assertEqual(inc_body["code"], "INCOGNITO_ACTIVE")
            finally:
                srv.shutdown()
                srv.server_close()
                st.close()

    def test_04_pair_queue_eviction_preserves_approved_and_scrubs_stale_plaintext(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "device_pair_requests.json"
            mgr = DevicePairRequestManager(storage_path=store_path, ttl_sec=120)
            mgr.MAX_REQ_PER_IP_PER_WINDOW = 100
            mgr.MAX_ACTIVE_REQUESTS = 3

            r1 = mgr.create_request(device_id="d1", device_name="D1", client_ip="127.0.0.1")
            mgr.approve(
                r1["request_id"],
                token="wctx_keep_me",
                token_id="tok_1",
                allowed_vaults=["notes"],
                scopes=["kb:ask"],
                host_name="h",
                fp="fp",
            )
            r2 = mgr.create_request(device_id="d2", device_name="D2", client_ip="127.0.0.1")
            mgr.reject(r2["request_id"])
            mgr.create_request(device_id="d3", device_name="D3", client_ip="127.0.0.1")
            # Adding r4 at capacity=3 should evict rejected r2, NOT undelivered approved r1
            mgr.create_request(device_id="d4", device_name="D4", client_ip="127.0.0.1")
            res1 = mgr.poll_status(r1["request_id"], r1["poll_secret"])
            self.assertEqual(res1["token"], "wctx_keep_me")

            # Simulate stale plaintext approved_at > 60s on disk -> scrubbed on reload
            raw = json.loads(store_path.read_text(encoding="utf-8"))
            raw["requests"]["pr_stale"] = {
                "request_id": "pr_stale",
                "device_id": "d_stale",
                "device_name": "DStale",
                "client_ip": "127.0.0.1",
                "verify_code": "123456",
                "poll_secret_sha256": "0" * 64,
                "status": "approved",
                "token": "wctx_stale_plaintext",
                "approved_at": time.time() - 75.0,
                "created_at": time.time() - 90.0,
                "expires_at": time.time() + 30.0,
            }
            store_path.write_text(json.dumps(raw), encoding="utf-8")
            DevicePairRequestManager(storage_path=store_path, ttl_sec=120)
            cleaned = json.loads(store_path.read_text(encoding="utf-8"))
            self.assertEqual(cleaned["requests"]["pr_stale"]["token"], "")

    def test_05_pair_approval_html_preserves_state_and_delegates_events(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st, srv, base_url, _ = _setup_console_with_vault(Path(td))
            try:
                # Hit Console server HTML handler via ConsoleState HTTP server? Wait: GatewayTest uses gateway only;
                # verify _DEVICE_PAIR_APPROVAL_HTML constant in console module directly for safe event delegation & state preservation
                from wiki_context.console import _DEVICE_PAIR_APPROVAL_HTML

                self.assertIn("selState", _DEVICE_PAIR_APPROVAL_HTML)
                self.assertIn("data-action=\"approve\"", _DEVICE_PAIR_APPROVAL_HTML)
                self.assertNotIn("onclick=", _DEVICE_PAIR_APPROVAL_HTML)
                self.assertIn("!r.ok", _DEVICE_PAIR_APPROVAL_HTML)
            finally:
                srv.shutdown()
                srv.server_close()
                st.close()
