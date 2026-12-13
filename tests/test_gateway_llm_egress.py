"""Tests for gateway LLM egress policies, sensitive iron law, omit_query propagation, and console CRUD."""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from wiki_context.config import save_domain_profile
from wiki_context.console import ConsoleState
from wiki_context.discovery import decode_pairing_code
from wiki_context.gateway import (
    MultiVaultGateway,
    TokenRegistry,
    create_http_server,
    normalize_llm_egress_policy,
    resolve_effective_llm_egress,
)
from wiki_context.scaffold import init_vault
from wiki_context.sync import sync_vault
from wiki_context.telemetry import TelemetryStore


def _http_json(
    url: str,
    *,
    token: str,
    method: str = "GET",
    payload: dict | None = None,
) -> tuple[int, dict]:
    headers = {"Authorization": f"Bearer {token}"}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class GatewayLlmEgressTest(unittest.TestCase):
    def test_normalize_and_resolve_truth_table(self) -> None:
        self.assertEqual(normalize_llm_egress_policy("ALLOW"), "allow")
        self.assertEqual(normalize_llm_egress_policy("only_local"), "only_local")
        self.assertEqual(normalize_llm_egress_policy("forbid"), "forbid")
        self.assertEqual(normalize_llm_egress_policy("bogus"), "")
        self.assertEqual(normalize_llm_egress_policy(None), "")

        # sensitive=True iron law overrides undeclared and allow -> only_local; forbid stays forbid
        self.assertEqual(resolve_effective_llm_egress("", vault_sensitive=True), "only_local")
        self.assertEqual(resolve_effective_llm_egress("allow", vault_sensitive=True), "only_local")
        self.assertEqual(resolve_effective_llm_egress("only_local", vault_sensitive=True), "only_local")
        self.assertEqual(resolve_effective_llm_egress("forbid", vault_sensitive=True), "forbid")

        # sensitive=False preserves explicit policy and maps empty -> undeclared
        self.assertEqual(resolve_effective_llm_egress("", vault_sensitive=False), "undeclared")
        self.assertEqual(resolve_effective_llm_egress("allow", vault_sensitive=False), "allow")
        self.assertEqual(resolve_effective_llm_egress("only_local", vault_sensitive=False), "only_local")
        self.assertEqual(resolve_effective_llm_egress("forbid", vault_sensitive=False), "forbid")

    def test_duplicate_token_digest_first_match_determinism(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tok_file = Path(td) / "tokens.json"
            tok_file.write_text(
                json.dumps(
                    {
                        "tokens": [
                            {
                                "uid": "first",
                                "token": "dup_secret",
                                "groups": ["all"],
                                "llm_egress_policy": "only_local",
                            },
                            {
                                "uid": "second",
                                "token": "dup_secret",
                                "groups": ["all"],
                                "llm_egress_policy": "allow",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            reg = TokenRegistry(token_file=tok_file)
            p, reason = reg.authenticate_with_reason("Bearer dup_secret")
            self.assertEqual(reason, "ok")
            self.assertIsNotNone(p)
            self.assertEqual(p.uid, "first")
            self.assertEqual(reg.get_token_llm_egress_policy("Bearer dup_secret"), "only_local")

    def test_gateway_vaults_whoami_and_telemetry_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            v_pub = root / "pub"
            v_priv = root / "priv"
            init_vault(v_pub, name="PublicKB", layout="en")
            (v_pub / "sources" / "grpc.md").write_text(
                "# gRPC Spec\nKeepalive interval is 30s.\n",
                encoding="utf-8",
            )
            save_domain_profile(v_pub, {"domain": "Public specs", "entity_hints": ["gRPC"]})
            sync_vault(v_pub)

            init_vault(v_priv, name="PrivateKB", layout="en")
            priv_cfg_path = v_priv / "vault.json"
            priv_cfg = json.loads(priv_cfg_path.read_text(encoding="utf-8"))
            priv_cfg["sensitive"] = True
            priv_cfg_path.write_text(json.dumps(priv_cfg), encoding="utf-8")
            (v_priv / "sources" / "secret.md").write_text(
                "# Private Plan\nConfidential milestone ALPHA-99.\n",
                encoding="utf-8",
            )
            sync_vault(v_priv)

            tok_file = root / "tokens.json"
            tok_file.write_text(
                json.dumps(
                    {
                        "tokens": [
                            {"uid": "legacy", "token": "tok_legacy", "groups": ["all"]},
                            {"uid": "u_allow", "token": "tok_allow", "groups": ["all"], "llm_egress_policy": "allow"},
                            {
                                "uid": "u_local",
                                "token": "tok_local",
                                "groups": ["all"],
                                "llm_egress_policy": "only_local",
                            },
                            {"uid": "u_forbid", "token": "tok_forbid", "groups": ["all"], "llm_egress_policy": "forbid"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            reg = TokenRegistry(env_tokens="env_user:envtok", token_file=tok_file)
            tel_db = root / "telemetry.db"
            tel = TelemetryStore(db_path=tel_db)
            with mock.patch.dict(os.environ, {"WCTX_USER": "gw_owner", "WCTX_INTERNAL_MODEL": "1"}):
                gw = MultiVaultGateway(
                    {"pub": v_pub, "priv": v_priv},
                    tokens=reg,
                    telemetry=tel,
                    instance_id="test-gw",
                )
            srv = create_http_server(gw, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            try:
                # 1. /v1/whoami & /v1/vaults matrix across tokens + env token
                cases = [
                    ("tok_legacy", "undeclared", "undeclared", "only_local"),
                    ("envtok", "undeclared", "undeclared", "only_local"),
                    ("tok_allow", "allow", "allow", "only_local"),
                    ("tok_local", "only_local", "only_local", "only_local"),
                    ("tok_forbid", "forbid", "forbid", "forbid"),
                ]
                for token, expected_whoami, expected_pub, expected_priv in cases:
                    st_who, who = _http_json(f"{base}/v1/whoami", token=token)
                    self.assertEqual(st_who, 200)
                    self.assertEqual(who.get("llm_egress_policy"), expected_whoami)

                    st_v, vresp = _http_json(f"{base}/v1/vaults", token=token)
                    self.assertEqual(st_v, 200)
                    by_id = {item["id"]: item for item in vresp["vaults"]}
                    self.assertTrue(by_id["pub"].get("supports_search"))
                    self.assertTrue(by_id["priv"].get("supports_search"))
                    self.assertFalse(by_id["pub"]["sensitive"])
                    self.assertEqual(by_id["pub"]["llm_egress"], expected_pub)
                    self.assertEqual(by_id["pub"]["domain_profile"].get("domain"), "Public specs")
                    self.assertTrue(by_id["priv"]["sensitive"])
                    self.assertEqual(by_id["priv"]["llm_egress"], expected_priv)

                # 2. /v1/context, /v1/search & /v1/read omit_query + only_local telemetry redaction
                st_ctx1, ctx1 = _http_json(
                    f"{base}/v1/context",
                    token="tok_allow",
                    method="POST",
                    payload={
                        "vault": "pub",
                        "question": "What is gRPC keepalive?",
                        "focus_terms": ["keepalive", "missingterm_xyz"],
                        "omit_query": True,
                    },
                )
                self.assertEqual(st_ctx1, 200)
                self.assertGreaterEqual(ctx1["primary_count"], 1)

                st_srch, srch = _http_json(
                    f"{base}/v1/search",
                    token="tok_allow",
                    method="POST",
                    payload={
                        "vault": "pub",
                        "query": "keepalive",
                        "k": 5,
                        "omit_query": True,
                    },
                )
                self.assertEqual(st_srch, 200)
                self.assertGreaterEqual(len(srch.get("hits") or []), 1)

                st_ctx2, _ = _http_json(
                    f"{base}/v1/context",
                    token="tok_local",
                    method="POST",
                    payload={
                        "vault": "pub",
                        "question": "gRPC keepalive secret",
                        "focus_terms": ["keepalive"],
                    },
                )
                self.assertEqual(st_ctx2, 200)

                st_read, _ = _http_json(
                    f"{base}/v1/read",
                    token="tok_local",
                    method="POST",
                    payload={"vault": "pub", "source": "sources/grpc.md", "start_line": 1, "end_line": 5},
                )
                self.assertEqual(st_read, 200)

                tel.flush()
                with contextlib.closing(sqlite3.connect(tel_db)) as con:
                    rows = con.execute(
                        "SELECT vault_id, tool, query_redacted, focus_terms_json, missing_concepts_json, hit_sources_json, primary_count "
                        "FROM mcp_invocations ORDER BY id ASC"
                    ).fetchall()
                self.assertGreaterEqual(len(rows), 4)
                self.assertTrue(any(r[1] == "wiki_search" for r in rows))
                for vault_id, tool, q_red, f_json, m_json, h_json, p_cnt in rows:
                    self.assertEqual(vault_id, "pub")
                    self.assertEqual(q_red, "")
                    self.assertEqual(f_json, "[]")
                    self.assertEqual(m_json, "[]")
                    self.assertEqual(h_json, "[]")
                    if tool == "wiki_context":
                        self.assertGreaterEqual(p_cnt, 1)
            finally:
                srv.shutdown()
                srv.server_close()
                gw.close()
                tel.close()

    def test_console_token_and_pairing_llm_egress_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "cfg"
            home_dir = root / "home"
            cfg_dir.mkdir()
            home_dir.mkdir()
            state = ConsoleState(config_dir=cfg_dir, client_home=home_dir, enable_watcher=False)
            try:
                created = state.create_token(
                    uid="alice",
                    label="Alice",
                    groups=["all"],
                    llm_egress_policy="only_local",
                )
                tok_id = created["record"]["id"]
                self.assertEqual(created["record"]["llm_egress_policy"], "only_local")
                listed = {r["id"]: r for r in state.list_tokens_public()}
                self.assertEqual(listed[tok_id]["llm_egress_policy"], "only_local")

                self.assertTrue(state.update_token(tok_id, llm_egress_policy="allow"))
                listed = {r["id"]: r for r in state.list_tokens_public()}
                self.assertEqual(listed[tok_id]["llm_egress_policy"], "allow")

                # Clearing back to undeclared ("")
                self.assertTrue(state.update_token(tok_id, llm_egress_policy=""))
                listed = {r["id"]: r for r in state.list_tokens_public()}
                self.assertEqual(listed[tok_id]["llm_egress_policy"], "")

                ticket = state.create_pairing_ticket(
                    allowed_vaults=["*"],
                    groups=["all"],
                    llm_egress_policy="forbid",
                    auto_start_gateway=False,
                    allow_loopback=True,
                )
                parsed = decode_pairing_code(ticket["code"], allow_loopback=True)
                redeemed = state.redeem_pairing_ticket(parsed["otp_id"], parsed["otp_secret"], client_label="MacBook")
                self.assertEqual(redeemed["record"]["llm_egress_policy"], "forbid")
                listed = {r["id"]: r for r in state.list_tokens_public()}
                self.assertEqual(listed[redeemed["record"]["id"]]["llm_egress_policy"], "forbid")
            finally:
                state.close()


if __name__ == "__main__":
    unittest.main()
