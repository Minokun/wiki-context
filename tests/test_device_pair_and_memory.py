"""Tests for LAN device 6-digit pairing approval and /v1/memory/{recall,save} endpoints."""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.compiler import compile_vault
from wiki_context.console import ConsoleState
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
        body = exc.read().decode("utf-8", errors="replace")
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


def test_device_six_digit_pairing_and_one_shot_token(tmp_path: Path):
    st, srv, base_url, _ = _setup_console_with_vault(tmp_path)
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
        assert status == 201
        req_id = req_res["request_id"]
        verify_code = req_res["verify_code"]
        poll_secret = req_res["poll_secret"]
        assert len(verify_code) == 6 and verify_code.isdigit()

        # Pending list excludes poll_secret
        listed = st.list_device_pair_requests()
        assert len(listed["requests"]) == 1
        assert "poll_secret" not in listed["requests"][0]

        # Wrong poll_secret gets 403
        st_bad, _ = _http_json(
            f"{base_url}/v1/pair/status/{req_id}",
            headers={"X-Wctx-Poll-Secret": "wrong-secret"},
        )
        assert st_bad == 403

        # Pending poll
        st_pend, pend_body = _http_json(
            f"{base_url}/v1/pair/status/{req_id}",
            headers={"X-Wctx-Poll-Secret": poll_secret},
        )
        assert st_pend == 200
        assert pend_body["status"] == "pending"

        # Approve on host using 6-digit code
        app_res = st.approve_device_pair_request(
            verify_code,
            allowed_vaults=["notes"],
            scopes=["kb:context", "kb:ask", "memory:read", "memory:write"],
        )
        assert app_res["ok"] is True

        # Device receives token on first poll
        st_ok, ok_body = _http_json(
            f"{base_url}/v1/pair/status/{req_id}",
            headers={"X-Wctx-Poll-Secret": poll_secret},
        )
        assert st_ok == 200
        assert ok_body["status"] == "approved"
        token = ok_body["token"]
        assert token.startswith("wctx_")
        assert ok_body["allowed_vaults"] == ["notes"]

        # Second poll does not re-expose raw token
        st_ok2, ok_body2 = _http_json(
            f"{base_url}/v1/pair/status/{req_id}",
            headers={"X-Wctx-Poll-Secret": poll_secret},
        )
        assert st_ok2 == 200
        assert ok_body2["token"] == ""
        assert ok_body2["token_delivered"] is True

        # Token works on /v1/capabilities and shows memory + pairing enabled
        cap_st, caps = _http_json(
            f"{base_url}/v1/capabilities",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert cap_st == 200
        assert caps["memory"]["read"] is True
        assert caps["memory"]["write"] is True
        assert caps["pairing"]["device_request"] is True

        # Rejection flow
        _, req2 = _http_json(
            f"{base_url}/v1/pair/request",
            method="POST",
            payload={"device_id": "eva_2", "device_name": "EVA 2"},
        )
        assert st.reject_device_pair_request(req2["verify_code"])["ok"] is True
        st_rej, rej_body = _http_json(
            f"{base_url}/v1/pair/status/{req2['request_id']}",
            headers={"X-Wctx-Poll-Secret": req2["poll_secret"]},
        )
        assert st_rej == 200
        assert rej_body["status"] == "rejected"
    finally:
        srv.shutdown()
        srv.server_close()
        st.close()


def test_gateway_memory_save_recall_scopes_and_incognito(tmp_path: Path, monkeypatch):
    st, srv, base_url, _ = _setup_console_with_vault(tmp_path)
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

        # Read-only token forbidden from /v1/memory/save
        st_ro, _ = _http_json(
            f"{base_url}/v1/memory/save",
            method="POST",
            headers={"Authorization": f"Bearer {ro_tok}"},
            payload={"text": "我喜欢美式咖啡"},
        )
        assert st_ro == 403

        # Read-write token can save & scrub secrets
        st_save, save_body = _http_json(
            f"{base_url}/v1/memory/save",
            method="POST",
            headers={"Authorization": f"Bearer {rw_tok}"},
            payload={"text": "书房路由器的默认信道是 36，别记私钥 0xAbCdEf0123456789AbCdEf0123456789AbCdEf01"},
        )
        assert st_save == 200
        assert save_body["ok"] is True
        assert save_body["speech"]

        # Recall finds the saved memory with secret redacted
        st_rec, rec_body = _http_json(
            f"{base_url}/v1/memory/recall",
            method="POST",
            headers={"Authorization": f"Bearer {ro_tok}"},
            payload={"query": "书房路由器信道"},
        )
        assert st_rec == 200
        assert rec_body["count"] >= 1
        assert "36" in rec_body["summary_speech"]
        assert "0xAbCdEf" not in rec_body["summary_speech"]

        # Incognito mode blocks both /v1/memory/recall and /v1/memory/save
        monkeypatch.setattr("wiki_context.memory.is_incognito_active", lambda *_a, **_kw: True)
        st_inc, inc_body = _http_json(
            f"{base_url}/v1/memory/recall",
            method="POST",
            headers={"Authorization": f"Bearer {ro_tok}"},
            payload={"query": "书房"},
        )
        assert st_inc == 403
        assert inc_body["code"] == "INCOGNITO_ACTIVE"
    finally:
        srv.shutdown()
        srv.server_close()
        st.close()
