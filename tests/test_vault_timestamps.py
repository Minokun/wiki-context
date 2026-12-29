"""Tests for vault creation and latest-update timestamps across local, IMA, DingTalk, and remote vaults."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from wiki_context.console import ConsoleState, _timestamp_from_generation_id, probe_remote_gateway
from wiki_context.gateway import MultiVaultGateway, TokenRegistry, create_http_server
from wiki_context.scaffold import init_vault
from wiki_context.sync import sync_vault


class VaultTimestampsTests(unittest.TestCase):
    def test_onboarded_local_vault_persists_and_returns_shanghai_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "notes"
            src.mkdir()
            (src / "readme.md").write_text("# Hello\n\nSome content.\n", encoding="utf-8")

            state = ConsoleState(
                config_dir=root / "cfg",
                client_home=root / "home",
                defer_vault_hydration=True,
                enable_watcher=False,
            )
            try:
                res = state.onboard_and_register(
                    path=str(src),
                    vault_id="local-notes",
                    name="本地笔记",
                    storage_mode="managed",
                    auto_compile=False,
                )
                ws = Path(res["workspace_path"])
                vj = json.loads((ws / "vault.json").read_text(encoding="utf-8"))
                self.assertTrue(str(vj.get("created_at") or "").endswith("+08:00"))

                items = state.list_vaults_detailed(skip_remote_probe=True)
                v = next(x for x in items if x["id"] == "local-notes")
                self.assertTrue(str(v.get("created_at") or "").endswith("+08:00"))
                self.assertTrue(str(v.get("added_at") or "").endswith("+08:00"))
                self.assertTrue(str(v.get("updated_at") or "").endswith("+08:00"))
                self.assertEqual(v["created_at"], v["added_at"])
                self.assertEqual(v["updated_at"], v["generated_at"])
            finally:
                state.close()

    def test_existing_local_vault_without_added_at_falls_back_to_vault_json_or_stat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            v_json = root / "with-json"
            init_vault(v_json, layout="zh", name="有创建时间")
            vj_path = v_json / "vault.json"
            vj_data = json.loads(vj_path.read_text(encoding="utf-8"))
            vj_data["created_at"] = "2026-10-01T00:00:00Z"
            vj_path.write_text(json.dumps(vj_data, ensure_ascii=False, indent=2), encoding="utf-8")

            v_stat = root / "stat-only"
            init_vault(v_stat, layout="zh", name="仅目录时间")
            vs_path = v_stat / "vault.json"
            vs_data = json.loads(vs_path.read_text(encoding="utf-8"))
            vs_data.pop("created_at", None)
            vs_path.write_text(json.dumps(vs_data, ensure_ascii=False, indent=2), encoding="utf-8")

            state = ConsoleState(
                config_dir=root / "cfg",
                client_home=root / "home",
                defer_vault_hydration=True,
                enable_watcher=False,
            )
            try:
                state._mutate_state(
                    lambda tx: tx.console["vaults"].extend([
                        {"id": "v-json", "kind": "local", "path": str(v_json), "name": "有创建时间"},
                        {"id": "v-stat", "kind": "local", "path": str(v_stat), "name": "仅目录时间"},
                    ])
                )

                items = state.list_vaults_detailed(skip_remote_probe=True)
                by_id = {x["id"]: x for x in items}
                self.assertEqual(by_id["v-json"]["created_at"], "2026-10-01T08:00:00+08:00")
                self.assertTrue(str(by_id["v-stat"]["created_at"] or "").endswith("+08:00"))
            finally:
                state.close()

    def test_ima_and_dingtalk_vaults_persist_added_at_and_pick_latest_updated_at(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = ConsoleState(
                config_dir=root / "cfg",
                client_home=root / "home",
                defer_vault_hydration=True,
                enable_watcher=False,
            )
            try:
                # IMA vault connect persists added_at
                class _FakeIma:
                    def __init__(self, **_kw):
                        pass

                    def list_kbs(self):
                        return []

                with patch("wiki_context.console.ImaClient", _FakeIma):
                    state.save_ima_credentials("cid-test", "key-test", verify=False)
                    ima_conn = state.connect_ima_kb(
                        kb_id="kb_ts",
                        kb_name="IMA时间测试",
                        sync_now=False,
                        async_sync=False,
                    )
                ima_vid = ima_conn["vault_id"]
                ima_rec = state.get_vault_record(ima_vid)
                self.assertTrue(str(ima_rec.get("added_at") or "").endswith("+08:00"))

                # Seed an index whose generated_at is older than ima_last_synced_at
                ima_vdir = Path(ima_rec["path"])
                (ima_vdir / "史料" / "a.md").write_text("# A\n\nBody.\n", encoding="utf-8")
                sync_vault(ima_vdir, rebuild=True)

                # DingTalk vault connect persists added_at
                state._update_dingtalk_config(
                    {"active_profile": "c1:u1", "corp_id": "c1", "corp_name": "Corp", "user_name": "Alice"}
                )
                dt_conn = state.connect_dingtalk_source(
                    source_type="dingtalk_wiki",
                    target_id="ws_ts",
                    name="钉钉时间测试",
                    sync_now=False,
                    async_sync=False,
                )
                dt_vid = dt_conn["vault_id"]
                dt_rec = state.get_vault_record(dt_vid)
                self.assertTrue(str(dt_rec.get("added_at") or "").endswith("+08:00"))

                dt_vdir = Path(dt_rec["path"])
                (dt_vdir / "史料" / "b.md").write_text("# B\n\nBody.\n", encoding="utf-8")
                sync_vault(dt_vdir, rebuild=True)

                future_ima = "2099-05-01T02:00:00Z"  # 2099-05-01T10:00:00+08:00
                future_dt = "2099-06-01T12:34:56+08:00"

                def _patch_sync_times(tx):
                    for row in tx.console["vaults"]:
                        if row.get("id") == ima_vid:
                            row["ima_last_synced_at"] = future_ima
                        elif row.get("id") == dt_vid:
                            row["dingtalk_last_synced_at"] = future_dt

                state._mutate_state(_patch_sync_times)

                items = state.list_vaults_detailed(skip_remote_probe=True)
                by_id = {x["id"]: x for x in items}
                self.assertEqual(by_id[ima_vid]["ima_last_synced_at"], future_ima)
                self.assertEqual(by_id[ima_vid]["updated_at"], "2099-05-01T10:00:00+08:00")
                self.assertEqual(by_id[dt_vid]["dingtalk_last_synced_at"], future_dt)
                self.assertEqual(by_id[dt_vid]["updated_at"], future_dt)
            finally:
                state.close()

    def test_gateway_exposes_generated_at_and_remote_vault_resolves_timestamps(self) -> None:
        self.assertEqual(
            _timestamp_from_generation_id("gen-20261218T214204-abcd1234"),
            "2026-12-18T21:42:04+08:00",
        )
        self.assertEqual(_timestamp_from_generation_id("gen-invalid"), "")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rem_dir = root / "remote_vault"
            init_vault(rem_dir, layout="zh", name="远端库")
            (rem_dir / "史料" / "doc.md").write_text("# Doc\n\nRemote body.\n", encoding="utf-8")
            sync_vault(rem_dir, rebuild=True)

            tok_file = root / "tokens.json"
            raw_tok = "tok_alice_ts_test_1"
            tok_file.write_text(
                json.dumps({
                    "tokens": [
                        {"uid": "alice", "token": raw_tok, "groups": ["all"], "allowed_vaults": ["rem"]},
                    ]
                }),
                encoding="utf-8",
            )
            reg = TokenRegistry(token_file=tok_file)

            gw = MultiVaultGateway({"rem": rem_dir}, tokens=reg)
            srv = create_http_server(gw, host="127.0.0.1", port=0)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                port = srv.server_address[1]
                base = f"http://127.0.0.1:{port}"

                for endpoint in ("/healthz", "/v1/vaults"):
                    req = urllib.request.Request(
                        f"{base}{endpoint}",
                        headers={"Authorization": f"Bearer {raw_tok}"},
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        payload = json.loads(resp.read().decode("utf-8"))
                    if endpoint == "/healthz":
                        v_meta = payload["vaults"]["rem"]
                    else:
                        v_meta = next(v for v in payload["vaults"] if v["id"] == "rem")
                    self.assertTrue(str(v_meta.get("generated_at") or "").endswith("+08:00"))

                probed = probe_remote_gateway(base, raw_tok)
                self.assertTrue(str(probed["vaults"][0].get("generated_at") or "").endswith("+08:00"))

                # Verify fallback from generation_id when generated_at is absent on remote probe
                state = ConsoleState(
                    config_dir=root / "cfg",
                    client_home=root / "home",
                    defer_vault_hydration=True,
                    enable_watcher=False,
                )
                try:
                    state._mutate_state(
                        lambda tx: tx.console["vaults"].extend([
                            {
                                "id": "rem-live",
                                "kind": "remote",
                                "remote_vault_id": "rem",
                                "gateway_url": base,
                                "name": "远端库",
                                "added_at": "2026-11-24T17:42:35Z",
                            },
                            {
                                "id": "rem-legacy",
                                "kind": "remote",
                                "remote_vault_id": "legacy",
                                "gateway_url": "http://legacy.local:8765",
                                "name": "旧远端库",
                                "added_at": "2026-11-25T00:00:00Z",
                            },
                        ])
                    )
                    rem_cfg = root / "cfg" / "remotes.json"
                    rem_cfg.write_text(
                        json.dumps(
                            {
                                "version": 2,
                                "credentials": {
                                    "rem-live": {"token": raw_tok},
                                    "rem-legacy": {"token": "tok-legacy"},
                                },
                            }
                        ),
                        encoding="utf-8",
                    )

                    live_list = state.list_vaults_detailed(skip_remote_probe=False)
                    by_id = {x["id"]: x for x in live_list}
                    self.assertEqual(by_id["rem-live"]["created_at"], "2026-11-25T01:42:35+08:00")
                    self.assertTrue(str(by_id["rem-live"]["updated_at"] or "").endswith("+08:00"))

                    # Direct probe fallback test with missing generated_at and generation_id timestamp
                    with patch(
                        "wiki_context.console.probe_remote_gateway",
                        return_value={
                            "gateway_url": "http://legacy.local:8765",
                            "uid": "bob",
                            "groups": [],
                            "allowed_vaults": ["legacy"],
                            "default_vault": "legacy",
                            "vaults": [
                                {
                                    "remote_vault_id": "legacy",
                                    "name": "旧远端库",
                                    "layout": "zh",
                                    "docs": 10,
                                    "sections": 20,
                                    "generation_id": "gen-20261210T091530-deadbeef",
                                    "generated_at": "",
                                }
                            ],
                        },
                    ):
                        fallback_list = state.list_vaults_detailed(refresh_remote=True, skip_remote_probe=False)
                        legacy_v = next(x for x in fallback_list if x["id"] == "rem-legacy")
                        self.assertEqual(legacy_v["created_at"], "2026-11-25T08:00:00+08:00")
                        self.assertEqual(legacy_v["updated_at"], "2026-12-10T09:15:30+08:00")
                        self.assertEqual(legacy_v["generated_at"], "2026-12-10T09:15:30+08:00")
                finally:
                    state.close()
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
