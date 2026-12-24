"""Regression tests for single-group token model, custom group_vaults, and ACL interop."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from wiki_context.console import (
    ConsoleState,
    normalize_group_vaults,
    resolve_groups_and_vaults,
)
from wiki_context.context import PrefixACLPolicy, Principal


class UserGroupsAndTokenAclTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg_dir = self.root / "cfg"
        self.home = self.root / "home"
        self.home.mkdir()
        self.state = ConsoleState(
            config_dir=self.cfg_dir,
            client_home=self.home,
            enable_watcher=False,
        )

    def tearDown(self) -> None:
        self.state.close()
        self._tmp.cleanup()

    def _row(self, tid: str) -> dict:
        return next(t for t in self.state.list_tokens_public() if t["id"] == tid)

    def test_principal_can_access_vault_does_not_bypass_for_admin_group(self) -> None:
        p = Principal(uid="legacy-admin", groups=("admin",), allowed_vaults=("wiki-safe",))
        self.assertTrue(p.can_access_vault("wiki-safe"))
        self.assertFalse(p.can_access_vault("wiki-secret"))

    def test_single_group_and_retired_admin_rejected_on_create_and_update(self) -> None:
        with self.assertRaises(ValueError):
            self.state.create_token(uid="u1", groups=["reader", "team-a"], allowed_vaults=["wiki-a"])
        with self.assertRaises(ValueError):
            self.state.create_token(uid="u2", groups=["admin"], allowed_vaults=["*"])
        with self.assertRaises(ValueError):
            self.state.create_token(uid="u3", groups=["*"], allowed_vaults=["*"])

        tok = self.state.create_token(uid="u4", groups=["reader"], allowed_vaults=["wiki-a"])
        tid = tok["record"]["id"]
        with self.assertRaises(ValueError):
            self.state.update_token(tid, groups=["reader", "team-a"])
        with self.assertRaises(ValueError):
            self.state.update_token(tid, groups=["admin"])

    def test_all_group_locks_wildcard_and_rejects_narrowed_vaults(self) -> None:
        with self.assertRaises(ValueError):
            self.state.create_token(uid="a1", groups=["all"], allowed_vaults=["wiki-a"])
        tok = self.state.create_token(uid="a2", groups=["all"])
        self.assertEqual(tok["record"]["groups"], ["all"])
        self.assertEqual(tok["record"]["allowed_vaults"], ["*"])

        tid = tok["record"]["id"]
        with self.assertRaises(ValueError):
            self.state.update_token(tid, allowed_vaults=["wiki-a"])

    def test_empty_allowed_vaults_preserved_for_memory_only_and_rejected_for_kb(self) -> None:
        # Memory-only token with explicit [] must stay [] (never widen to ["*"]).
        mem_tok = self.state.create_token(
            uid="watch",
            groups=["reader"],
            allowed_vaults=[],
            scopes=["memory:read", "memory:write"],
        )
        self.assertEqual(mem_tok["record"]["allowed_vaults"], [])
        mem_principal = self.state.token_registry.authenticate(f"Bearer {mem_tok['token']}")
        self.assertIsNotNone(mem_principal)
        self.assertEqual(mem_principal.allowed_vaults, ())
        self.assertFalse(mem_principal.can_access_vault("wiki-a"))

        # KB-scoped token with explicit [] must raise ValueError.
        with self.assertRaises(ValueError):
            self.state.create_token(
                uid="kb-empty",
                groups=["reader"],
                allowed_vaults=[],
                scopes=["kb:context"],
            )

        # Updating a restricted KB reader token to [] must raise (never widen to ["*"]).
        kb_tok = self.state.create_token(uid="kb-user", groups=["reader"], allowed_vaults=["wiki-a"])
        kb_tid = kb_tok["record"]["id"]
        with self.assertRaises(ValueError):
            self.state.update_token(kb_tid, allowed_vaults=[])
        self.assertEqual(self._row(kb_tid)["allowed_vaults"], ["wiki-a"])

        # Promoting a memory-only [] token to kb:context without adding vaults must raise.
        with self.assertRaises(ValueError):
            self.state.update_token(mem_tok["record"]["id"], scopes=["kb:context", "memory:read"])

    def test_save_group_vaults_validation_sync_and_no_legacy_all_escalation(self) -> None:
        for bad in (
            {"all": ["*"]},
            {"reader": ["wiki-a"]},
            {"admin": ["*"]},
            {"*": ["wiki-a"]},
            {"   ": ["wiki-a"]},
            {"dept": []},
            {"dept": ["  "]},
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                self.state.save_group_vaults(bad)

        # Seed a legacy narrowed `all` token and a legacy `admin` token directly in tokens.json.
        doc = self.state._load_tokens_doc()
        doc["tokens"].extend([
            {
                "id": "tok_leg_all",
                "uid": "legacy-all",
                "token_sha256": "a" * 64,
                "groups": ["all"],
                "allowed_vaults": ["wiki-safe"],
            },
            {
                "id": "tok_leg_adm",
                "uid": "legacy-adm",
                "token_sha256": "b" * 64,
                "groups": ["admin"],
                "allowed_vaults": ["wiki-safe"],
            },
        ])
        self.state._save_tokens_doc(doc)

        # Saving an unrelated custom group must NOT widen legacy `all` to ["*"].
        res = self.state.save_group_vaults({"finance": ["wiki-a", "wiki-b"]})
        self.assertEqual(res["group_vaults"], {"finance": ["wiki-a", "wiki-b"]})
        self.assertEqual(res["updated_tokens"], 0)
        self.assertEqual(self._row("tok_leg_all")["allowed_vaults"], ["wiki-safe"])
        self.assertEqual(self._row("tok_leg_all")["groups"], ["all"])

        # Updating non-group fields on legacy tokens must NOT silently drop/rewrite groups or vaults.
        self.assertTrue(self.state.update_token("tok_leg_adm", label="Legacy Admin Renamed"))
        self.assertEqual(self._row("tok_leg_adm")["groups"], ["admin"])
        self.assertEqual(self._row("tok_leg_adm")["allowed_vaults"], ["wiki-safe"])
        self.assertTrue(self.state.update_token("tok_leg_all", label="Legacy All Renamed", groups=["all"], allowed_vaults=["wiki-safe"]))
        self.assertEqual(self._row("tok_leg_all")["groups"], ["all"])
        self.assertEqual(self._row("tok_leg_all")["allowed_vaults"], ["wiki-safe"])

        # Order-insensitive match when creating/updating tokens in a custom group.
        fin_tok = self.state.create_token(
            uid="fin-user",
            groups=["finance"],
            allowed_vaults=["wiki-b", "wiki-a"],
        )
        self.assertEqual(fin_tok["record"]["allowed_vaults"], ["wiki-a", "wiki-b"])
        fin_id = fin_tok["record"]["id"]
        with self.assertRaises(ValueError):
            self.state.update_token(fin_id, allowed_vaults=["wiki-a"])

        # Changing custom group vaults syncs tokens and hot-reloads TokenRegistry.
        upd = self.state.save_group_vaults({"finance": ["wiki-fin"]})
        self.assertEqual(upd["updated_tokens"], 1)
        self.assertEqual(self._row(fin_id)["allowed_vaults"], ["wiki-fin"])
        fin_principal = self.state.token_registry.authenticate(f"Bearer {fin_tok['token']}")
        self.assertIsNotNone(fin_principal)
        self.assertEqual(fin_principal.allowed_vaults, ("wiki-fin",))

        # Switching a reader token into a custom group auto-syncs vaults to that group.
        r_tok = self.state.create_token(uid="mover", groups=["reader"], allowed_vaults=["wiki-other"])
        self.state.update_token(r_tok["record"]["id"], groups=["finance"])
        self.assertEqual(self._row(r_tok["record"]["id"])["allowed_vaults"], ["wiki-fin"])

        # Direct helper check: wildcard collapsing & set equality.
        self.assertEqual(normalize_group_vaults({"g": ["a", "*", "b"]}), {"g": ["*"]})
        self.assertEqual(
            resolve_groups_and_vaults(["g"], ["*"], group_vaults={"g": ["a", "*"]}),
            (["g"], ["*"]),
        )

    def test_directory_acl_interop_prevents_custom_group_lockout(self) -> None:
        # 1. Existing ACL rules -> adding a new custom group seeds allow: ["**"]
        self.state.save_acl_rules({"reader": {"allow": ["public/"], "deny": []}})
        self.state.save_group_vaults({"finance": ["wiki-fin"]})
        acl_after_group = self.state.get_acl_rules()
        self.assertEqual(acl_after_group["finance"], {"allow": ["**"], "deny": []})

        pol = PrefixACLPolicy(acl_after_group)
        p_fin = Principal(uid="f", groups=("finance",), allowed_vaults=("wiki-fin",))
        self.assertTrue(pol.can_access_source(p_fin, "secret/report.md"))

        # 2. Saving ACL without mentioning an existing custom group preserves/seeds allow: ["**"]
        self.state.save_group_vaults({"finance": ["wiki-fin"], "ops": ["wiki-ops"]})
        self.state.save_acl_rules({"reader": {"allow": ["public/"], "deny": []}})
        acl_after_save = self.state.get_acl_rules()
        self.assertEqual(acl_after_save["finance"], {"allow": ["**"], "deny": []})
        self.assertEqual(acl_after_save["ops"], {"allow": ["**"], "deny": []})

        # 3. Updating a custom group's explicit ACL deny rule is preserved on later saves
        self.state.save_acl_rules({
            "reader": {"allow": ["public/"], "deny": []},
            "finance": {"allow": ["**"], "deny": ["hr/"]},
        })
        self.state.save_acl_rules({"reader": {"allow": ["docs/"], "deny": []}})
        self.assertEqual(self.state.get_acl_rules()["finance"], {"allow": ["**"], "deny": ["hr/"]})

    def test_rename_vault_id_syncs_group_vaults(self) -> None:
        vault_dir = self.root / "legacy"
        vault_dir.mkdir(parents=True)
        (vault_dir / "doc.md").write_text("# Doc\n\nContent.\n", encoding="utf-8")
        self.state.onboard_and_register(path=str(vault_dir), vault_id="kb-old", name="Old", layout="en")
        self.state.save_group_vaults({"team": ["kb-old", "other"]})
        tok = self.state.create_token(uid="member", groups=["team"])
        self.assertEqual(tok["record"]["allowed_vaults"], ["kb-old", "other"])

        self.state.rename_vault_id("kb-old", "kb-new", sync_clients=False)
        self.assertEqual(self.state.get_group_vaults()["team"], ["kb-new", "other"])
        self.assertEqual(self._row(tok["record"]["id"])["allowed_vaults"], ["kb-new", "other"])

        # Subsequent save_group_vaults must not revert the token to kb-old.
        self.state.save_group_vaults(self.state.get_group_vaults())
        self.assertEqual(self._row(tok["record"]["id"])["allowed_vaults"], ["kb-new", "other"])

    def test_playground_group_principal_respects_group_vaults(self) -> None:
        self.state.save_group_vaults({"finance": ["wiki-fin"]})
        p_fin, kind = self.state._resolve_playground_principal({"type": "group", "groups": ["finance"]})
        self.assertEqual(kind, "group")
        self.assertEqual(p_fin.allowed_vaults, ("wiki-fin",))
        self.assertTrue(p_fin.can_access_vault("wiki-fin"))
        self.assertFalse(p_fin.can_access_vault("wiki-hr"))

        p_reader, _ = self.state._resolve_playground_principal({"type": "group", "groups": ["reader"]})
        self.assertEqual(p_reader.allowed_vaults, ("*",))

    def test_create_pairing_ticket_validates_group_and_vaults_upfront(self) -> None:
        self.state.save_group_vaults({"finance": ["wiki-fin"]})
        with self.assertRaises(ValueError):
            self.state.create_pairing_ticket(
                groups=["all"],
                allowed_vaults=["wiki-fin"],
                auto_start_gateway=False,
                allow_loopback=True,
                urls_override=["http://127.0.0.1:8090"],
            )
        with self.assertRaises(ValueError):
            self.state.create_pairing_ticket(
                groups=["finance"],
                allowed_vaults=["wiki-other"],
                auto_start_gateway=False,
                allow_loopback=True,
                urls_override=["http://127.0.0.1:8090"],
            )
        with self.assertRaises(ValueError):
            self.state.create_pairing_ticket(
                groups=["admin"],
                allowed_vaults=["*"],
                auto_start_gateway=False,
                allow_loopback=True,
                urls_override=["http://127.0.0.1:8090"],
            )
        with self.assertRaises(ValueError):
            self.state.create_pairing_ticket(
                groups=["reader"],
                allowed_vaults=[],
                auto_start_gateway=False,
                allow_loopback=True,
                urls_override=["http://127.0.0.1:8090"],
            )


if __name__ == "__main__":
    unittest.main()
