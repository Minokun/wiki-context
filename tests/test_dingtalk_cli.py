"""Unit tests for `wctx dingtalk` headless CLI subcommands and Gateway config_dir wiring."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.cli import main as cli_main  # noqa: E402
from wiki_context.dws_client import _write_auth_state_unlocked  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402


class TestDingTalkCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg_dir = self.root / "wctx-cfg"
        self.cfg_dir.mkdir(parents=True, exist_ok=True)
        self.dws_home = self.root / "custom-dws-home"
        self.dws_cfg_dir = self.dws_home / ".dws"
        self.dws_cfg_dir.mkdir(parents=True, exist_ok=True)
        self.v_wiki = self.root / "v-wiki"
        self.v_min = self.root / "v-min"
        self.v_chat = self.root / "v-chat"
        for vp, name in ((self.v_wiki, "Wiki库"), (self.v_min, "听记库"), (self.v_chat, "群聊库")):
            init_vault(vp, layout="zh", name=name)
        vj = json.loads((self.v_chat / "vault.json").read_text(encoding="utf-8"))
        vj["sensitive"] = True
        vj["llm_egress"] = "only_local"
        vj["redaction_epoch"] = 3
        (self.v_chat / "vault.json").write_text(json.dumps(vj, ensure_ascii=False, indent=2), encoding="utf-8")

        console_doc = {
            "version": 2,
            "instance_id": "inst-test",
            "dingtalk": {"active_profile": "prof-a", "corp_name": "测试组织"},
            "vaults": [
                {
                    "id": "dt-wiki-1",
                    "kind": "local",
                    "source_type": "dingtalk_wiki",
                    "dingtalk_profile": "prof-a",
                    "dingtalk_target_id": "ws-1",
                    "name": "Wiki库",
                    "path": str(self.v_wiki),
                },
                {
                    "id": "dt-min-1",
                    "kind": "local",
                    "source_type": "dingtalk_minutes",
                    "dingtalk_profile": "prof-a",
                    "dingtalk_target_id": "all:days-30",
                    "dingtalk_filter": {"scope": "all", "days": 30},
                    "name": "听记库",
                    "path": str(self.v_min),
                },
                {
                    "id": "dt-chat-1",
                    "kind": "local",
                    "source_type": "dingtalk_chat",
                    "dingtalk_profile": "prof-a",
                    "dingtalk_target_id": "allowlist:cid-1,cid-2",
                    "dingtalk_filter": {"chat_scope_mode": "allowlist", "conversation_ids": ["cid-1", "cid-2"]},
                    "name": "群聊库",
                    "path": str(self.v_chat),
                },
            ],
        }
        (self.cfg_dir / "console.json").write_text(json.dumps(console_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli_main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_status_separates_config_dir_and_dws_home(self) -> None:
        _write_auth_state_unlocked(self.dws_cfg_dir, {"auth_epoch": 4, "state": "ACTIVE", "revoked_profiles": []})
        rc, out, err = self._run_cli([
            "dingtalk", "status",
            "--config-dir", str(self.cfg_dir),
            "--dws-home", str(self.dws_home),
        ])
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["config_dir"], str(self.cfg_dir.resolve()))
        self.assertEqual(payload["dws_home"], str(self.dws_home.resolve()))
        self.assertEqual(payload["dws_cfg_dir"], str(self.dws_cfg_dir.resolve()))
        self.assertEqual(payload["auth_epoch"], 4)
        self.assertEqual(payload["active_profile"], "prof-a")
        self.assertEqual(len(payload["connected_vaults"]), 3)

    def test_headless_sync_all_and_single_vault_semantics(self) -> None:
        _write_auth_state_unlocked(self.dws_cfg_dir, {"auth_epoch": 1, "state": "ACTIVE", "revoked_profiles": []})
        chat_kwargs: dict[str, object] = {}

        def _fake_wiki(_runner, **kw):
            return {"ok": True, "status": "SUCCEEDED", "synced_at": "2026-12-21T16:00:00+08:00", "index_report": {"noop": True}}

        def _fake_min(_runner, **kw):
            return {"ok": False, "status": "PARTIAL_SAVED", "synced_at": "2026-12-21T16:05:00+08:00", "index_report": {"noop": True}}

        def _fake_chat(_runner, **kw):
            chat_kwargs.update(kw)
            return {
                "ok": True,
                "status": "SUCCEEDED",
                "synced_at": "2026-12-21T16:10:00+08:00",
                "dm_skipped_count": 2,
                "fetch_mode": "per_group_fallback",
                "index_report": {"noop": True},
            }

        with (
            mock.patch("wiki_context.dingtalk_sync.sync_dingtalk_wiki_to_vault", side_effect=_fake_wiki),
            mock.patch("wiki_context.dingtalk_sync.sync_dingtalk_minutes_to_vault", side_effect=_fake_min),
            mock.patch("wiki_context.dingtalk_chat_sync.sync_dingtalk_chat_to_vault", side_effect=_fake_chat),
        ):
            rc, out, err = self._run_cli([
                "dingtalk", "sync", "--all", "--force",
                "--config-dir", str(self.cfg_dir),
                "--dws-home", str(self.dws_home),
            ])
        self.assertEqual(rc, 0, err)
        res = json.loads(out)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["results"]), 3)
        self.assertTrue(chat_kwargs["sensitive"])
        self.assertEqual(chat_kwargs["expected_redaction_epoch"], 3)
        self.assertEqual(chat_kwargs["conversation_ids"], ["cid-1", "cid-2"])

        saved = json.loads((self.cfg_dir / "console.json").read_text(encoding="utf-8"))
        by_id = {v["id"]: v for v in saved["vaults"]}
        self.assertEqual(by_id["dt-wiki-1"]["dingtalk_last_synced_at"], "2026-12-21T16:00:00+08:00")
        self.assertEqual(by_id["dt-min-1"].get("dingtalk_last_synced_at", ""), "")
        self.assertEqual(by_id["dt-min-1"]["dingtalk_last_partial_at"], "2026-12-21T16:05:00+08:00")
        self.assertEqual(by_id["dt-chat-1"]["dingtalk_dm_skipped_count"], 2)
        self.assertEqual(by_id["dt-chat-1"]["dingtalk_fetch_mode"], "per_group_fallback")

        # LOGGED_OUT fails non-zero
        _write_auth_state_unlocked(self.dws_cfg_dir, {"auth_epoch": 2, "state": "LOGGED_OUT", "revoked_profiles": []})
        rc_out, _, err_out = self._run_cli([
            "dingtalk", "sync", "--vault", "dt-wiki-1",
            "--config-dir", str(self.cfg_dir),
            "--dws-home", str(self.dws_home),
        ])
        self.assertNotEqual(rc_out, 0)
        self.assertIn("LOGGED_OUT", err_out)

    def test_serve_sync_clients_and_digest_forwarding(self) -> None:
        with mock.patch("wiki_context.dingtalk_mcp.run_dingtalk_mcp_stdio", return_value=0) as m_srv:
            rc, _, err = self._run_cli([
                "dingtalk", "serve",
                "--config-dir", str(self.cfg_dir),
                "--dws-home", str(self.dws_home),
            ])
        self.assertEqual(rc, 0, err)
        m_srv.assert_called_once_with(self.cfg_dir.resolve(), dws_home=self.dws_home.resolve())

        with mock.patch("wiki_context.clients.sync_dingtalk_mcp_clients", return_value=[{"client_id": "claude"}]) as m_cli:
            rc2, out2, err2 = self._run_cli([
                "dingtalk", "sync-clients", "--disable",
                "--config-dir", str(self.cfg_dir),
                "--dws-home", str(self.dws_home),
            ])
        self.assertEqual(rc2, 0, err2)
        m_cli.assert_called_once_with(self.cfg_dir.resolve(), enable=False, dws_home=self.dws_home.resolve())
        self.assertFalse(json.loads(out2)["enabled"])

        with mock.patch("wiki_context.dingtalk_digest.generate_dingtalk_digests", return_value={"ok": True, "dry_run": True}) as m_dig:
            rc3, out3, err3 = self._run_cli([
                "dingtalk", "digest",
                "--vault", "dt-chat-1",
                "--period", "monthly",
                "--min-messages", "3",
                "--dry-run",
                "--config-dir", str(self.cfg_dir),
            ])
        self.assertEqual(rc3, 0, err3)
        m_dig.assert_called_once_with(
            self.v_chat.resolve(),
            period="monthly",
            min_messages=3,
            config_dir=self.cfg_dir.resolve(),
            dry_run=True,
        )
        self.assertTrue(json.loads(out3)["dry_run"])

    def test_gateway_cli_passes_config_dir(self) -> None:
        fake_gw = mock.MagicMock()
        fake_gw.default_vault_id = "dt-wiki-1"
        fake_srv = mock.MagicMock()
        fake_srv.serve_forever.side_effect = KeyboardInterrupt()
        fake_ctx = {
            "telemetry": mock.MagicMock(),
            "instance_id": "",
            "fp": "",
            "on_redeem_pairing": None,
            "pair_request_manager": None,
            "memory_engine": None,
            "llm_runtime_provider": lambda: {},
            "remote_vaults_provider": lambda: [],
        }
        with (
            mock.patch("wiki_context.cli.load_console_vault_map", return_value=({"dt-wiki-1": self.v_wiki}, self.cfg_dir / "tokens.json")),
            mock.patch("wiki_context.cli.build_standalone_gateway_context", return_value=fake_ctx),
            mock.patch("wiki_context.cli.MultiVaultGateway", return_value=fake_gw) as m_gw,
            mock.patch("wiki_context.cli.GatewayAskManager"),
            mock.patch("wiki_context.cli.create_http_server", return_value=fake_srv),
        ):
            rc, _, err = self._run_cli(["gateway", "--config-dir", str(self.cfg_dir)])
        self.assertEqual(rc, 0, err)
        self.assertEqual(m_gw.call_args.kwargs.get("config_dir"), str(self.cfg_dir))


if __name__ == "__main__":
    unittest.main()
