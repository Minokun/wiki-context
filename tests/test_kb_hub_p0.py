"""P0 tests for the Unified Read-Only Knowledge Hub (`wiki-kb`) & decoupled `wiki-memory`."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from wiki_context.config import VaultConfig, compute_vault_policy_key  # noqa: E402
from wiki_context.context import (  # noqa: E402
    PrefixACLPolicy,
    Principal,
    policy_for_vault,
    resolve_local_principal,
)
from wiki_context.indexer import rebuild_index  # noqa: E402
from wiki_context.kb_hub import (  # noqa: E402
    HUB_TOOLS_SPEC,
    KBHubService,
    VaultRegistryEntry,
)
from wiki_context.memory import (  # noqa: E402
    MemoryStore,
    ReadOnlyVaultErrataReader,
    check_note_access_for_vault,
)
from wiki_context.memory_mcp import GlobalMemoryService  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.search import GlobalSQLiteBudget  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


def _make_vault(
    root: Path,
    *,
    name: str,
    docs: dict[str, str],
    wiki_pages: dict[str, str] | None = None,
    domain_profile: dict | None = None,
    sensitive: bool = False,
    llm_egress: str = "",
    acl: dict[str, dict[str, list[str]]] | None = None,
) -> Path:
    init_vault(root, name=name)
    for rel, body in docs.items():
        p = root / "sources" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    for rel, body in (wiki_pages or {}).items():
        p = root / "wiki" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    cfg_p = root / "vault.json"
    cfg_data = json.loads(cfg_p.read_text(encoding="utf-8"))
    cfg_data["name"] = name
    cfg_data["sensitive"] = sensitive
    if llm_egress:
        cfg_data["llm_egress"] = llm_egress
    if domain_profile is not None:
        cfg_data["domain_profile"] = domain_profile
    if acl is not None:
        cfg_data["acl"] = acl
    cfg_p.write_text(json.dumps(cfg_data, ensure_ascii=False, indent=2), encoding="utf-8")
    sync_vault(root)
    rebuild_index(root)
    return root


def _write_console(
    cfg_dir: Path,
    vaults: list[dict],
    *,
    local_principals: dict[str, list[str]] | None = None,
) -> Path:
    cfg_dir.mkdir(parents=True, exist_ok=True)
    data: dict = {"vaults": vaults}
    if local_principals is not None:
        data["local_principals"] = local_principals
    p = cfg_dir / "console.json"
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


class TestHubToolSpecContract(unittest.TestCase):
    def test_seven_strictly_read_only_tools_and_size_budget(self) -> None:
        names = [t["name"] for t in HUB_TOOLS_SPEC]
        self.assertEqual(
            names,
            [
                "kb_discover",
                "kb_context",
                "kb_search",
                "kb_read",
                "kb_list",
                "kb_inspect_visual",
                "kb_status",
            ],
        )
        for tool in HUB_TOOLS_SPEC:
            ann = tool.get("annotations") or {}
            self.assertIs(ann.get("readOnlyHint"), True, tool["name"])
            self.assertIs(ann.get("destructiveHint"), False, tool["name"])
        raw = json.dumps(HUB_TOOLS_SPEC, ensure_ascii=False)
        self.assertLessEqual(len(raw), 4500, f"HUB_TOOLS_SPEC too large: {len(raw)} chars")
        for forbidden in ("wiki_remember", "wiki_forget", "memory_save", "memory_forget", "memory_recall"):
            self.assertNotIn(forbidden, names)


class TestStrictVaultConfigAndPrincipal(unittest.TestCase):
    def test_strict_load_rejects_invalid_configs_without_dotfile_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vdir = Path(td) / "v"
            vdir.mkdir()
            # Valid .vault.json exists, but corrupt vault.json must NOT fall back to it.
            (vdir / ".vault.json").write_text(json.dumps({"name": "fallback"}), encoding="utf-8")
            (vdir / "vault.json").write_text("{broken json", encoding="utf-8")
            with self.assertRaises(ValueError):
                VaultConfig.load(vdir, strict=True)

            # Non-bool sensitive
            (vdir / "vault.json").write_text(json.dumps({"sensitive": "yes"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                VaultConfig.load(vdir, strict=True)

            # Invalid llm_egress
            (vdir / "vault.json").write_text(json.dumps({"llm_egress": "cloud_ok"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                VaultConfig.load(vdir, strict=True)

            # Invalid acl structure
            (vdir / "vault.json").write_text(json.dumps({"acl": "everyone"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                VaultConfig.load(vdir, strict=True)

            # Path traversal directory
            (vdir / "vault.json").write_text(json.dumps({"sources_dir": "../escape"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                VaultConfig.load(vdir, strict=True)

            # Unreadable vault.json (simulated PermissionError so it works even as root)
            (vdir / "vault.json").write_text(json.dumps({"name": "ok"}), encoding="utf-8")
            with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
                with self.assertRaises((PermissionError, ValueError, OSError)):
                    VaultConfig.load(vdir, strict=True)

            # Policy key changes when policy changes
            (vdir / "vault.json").write_text(json.dumps({"name": "ok", "sensitive": False}), encoding="utf-8")
            cfg1 = VaultConfig.load(vdir, strict=True)
            key1 = compute_vault_policy_key(vdir, cfg1)
            (vdir / "vault.json").write_text(json.dumps({"name": "ok", "sensitive": True}), encoding="utf-8")
            cfg2 = VaultConfig.load(vdir, strict=True)
            key2 = compute_vault_policy_key(vdir, cfg2)
            self.assertNotEqual(key1, key2)

    def test_resolve_local_principal_no_implicit_all_or_os_user(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            vdir = Path(td) / "v"
            _make_vault(
                vdir,
                name="ACL Vault",
                docs={"eng/doc.md": "engine doc"},
                acl={"eng": {"allow": ["sources/eng/*"]}},
            )
            cfg = VaultConfig.load(vdir, strict=True)
            _write_console(cfg_dir, [], local_principals={"alice": ["eng", "ops"]})

            # OS USER must not grant identity or groups=("all",)
            p_anon, meta_anon = resolve_local_principal(cfg, cfg_dir, env={"USER": "alice"})
            self.assertEqual(p_anon.uid, "anonymous")
            self.assertEqual(p_anon.groups, ())
            self.assertFalse(meta_anon["explicit_uid"])
            self.assertTrue(meta_anon["acl_restricted"])

            # Explicit uid without groups stays restricted
            p_nogrp, meta_nogrp = resolve_local_principal(cfg, cfg_dir, env={"WCTX_USER": "bob"})
            self.assertEqual(p_nogrp.uid, "bob")
            self.assertEqual(p_nogrp.groups, ())
            self.assertTrue(meta_nogrp["acl_restricted"])

            # Explicit uid with groups in console.json
            p_alice, meta_alice = resolve_local_principal(cfg, cfg_dir, env={"WCTX_USER": "alice"})
            self.assertEqual(p_alice.uid, "alice")
            self.assertEqual(p_alice.groups, ("eng", "ops"))
            self.assertFalse(meta_alice["acl_restricted"])

            # Explicit groups via WCTX_GROUPS
            p_bob, meta_bob = resolve_local_principal(
                cfg, cfg_dir, env={"WCTX_USER": "bob", "WCTX_GROUPS": "eng, viewer"}
            )
            self.assertEqual(p_bob.groups, ("eng", "viewer"))
            self.assertFalse(meta_bob["acl_restricted"])


class TestVaultNoteACL(unittest.TestCase):
    def test_check_note_access_blocks_unanchored_and_slashless_wiki_ref(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vdir = Path(td) / "v"
            _make_vault(
                vdir,
                name="Controlled",
                docs={
                    "eng/spec.md": "eng spec body",
                    "hr/salary.md": "hr salary body",
                },
                wiki_pages={
                    "unanchored.md": "---\ntitle: Unanchored\n---\nwiki body\n",
                },
                acl={
                    "eng": {"allow": ["sources/eng/*"]},
                    "notes_only": {"allow": ["notes/*"]},
                    "none": {"deny": ["*"]},
                },
            )
            cfg = VaultConfig.load(vdir, strict=True)
            pol = policy_for_vault(cfg)
            self.assertIsInstance(pol, PrefixACLPolicy)
            self.assertTrue(pol.public_wiki_without_sources)

            store = MemoryStore(vdir, cfg=cfg)
            unanchored = store.remember("unanchored note", kind="insight", related_sources=[])
            eng_note = store.remember("eng note", kind="errata", related_sources=["sources/eng/spec.md"])
            slashless_wiki = store.remember("slashless wiki note", kind="errata", related_sources=["wiki/unanchored.md"])

            p_eng = Principal(uid="u1", groups=("eng",))
            p_notes = Principal(uid="u2", groups=("notes_only",))
            p_none = Principal(uid="u3", groups=("none",))

            # Unanchored note blocked under eng and deny:*
            self.assertFalse(store.can_access_note(pol, p_eng, unanchored))
            self.assertFalse(store.can_access_note(pol, p_none, unanchored))
            # Allowed when notes/* is explicitly permitted
            self.assertTrue(store.can_access_note(pol, p_notes, unanchored))

            # Eng errata allowed for eng, blocked for none & notes_only
            self.assertTrue(store.can_access_note(pol, p_eng, eng_note))
            self.assertFalse(store.can_access_note(pol, p_none, eng_note))
            self.assertFalse(store.can_access_note(pol, p_notes, eng_note))

            # Slashless/empty wiki_ref blocked for eng & none under controlled PrefixACLPolicy
            self.assertFalse(
                check_note_access_for_vault(cfg, pol, p_eng, slashless_wiki, lambda _ref: ())
            )
            self.assertFalse(
                check_note_access_for_vault(cfg, pol, p_eng, slashless_wiki, lambda _ref: ("unanchored",))
            )
            # Compiled wiki policy default stays untouched
            self.assertTrue(pol.can_access_wiki(p_eng, "wiki/unanchored.md", []))
            self.assertTrue(pol.public_wiki_without_sources)


class TestMemoryMCPVaultScoped(unittest.TestCase):
    def test_vault_save_recall_forget_and_acl_and_cap_lift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            vdir = Path(td) / "v_acl"
            _make_vault(
                vdir,
                name="Eng Vault",
                docs={
                    "eng/spec.md": "eng spec alpha",
                    "hr/secret.md": "hr secret beta",
                },
                acl={
                    "eng": {"allow": ["sources/eng/*"]},
                    "hr": {"allow": ["sources/hr/*"]},
                },
            )
            v_sens = Path(td) / "v_sens"
            _make_vault(v_sens, name="Sens Vault", docs={"a.md": "sensitive"}, sensitive=True)
            v_bad = Path(td) / "v_bad"
            v_bad.mkdir()
            (v_bad / "vault.json").write_text("{corrupt", encoding="utf-8")

            _write_console(
                cfg_dir,
                [
                    {"id": "eng-v", "name": "Eng Vault", "kind": "local", "path": str(vdir)},
                    {"id": "sens-v", "name": "Sens Vault", "kind": "local", "path": str(v_sens), "sensitive": True},
                    {"id": "bad-v", "name": "Bad Vault", "kind": "local", "path": str(v_bad)},
                    {"id": "rem-v", "name": "Remote Vault", "kind": "remote", "gateway_url": "http://127.0.0.1:9999"},
                ],
                local_principals={"eng_user": ["eng"], "hr_user": ["hr"]},
            )

            # Seed an HR note directly in the vault store
            hr_store = MemoryStore(vdir)
            hr_note = hr_store.remember(
                "HR payroll formula uses coefficient 42 for bonus payout",
                kind="errata",
                related_sources=["sources/hr/secret.md"],
            )

            env_eng = {"WCTX_USER": "eng_user", "WCTX_INTERNAL_MODEL": "0"}
            with mock.patch.dict(os.environ, env_eng, clear=False):
                os.environ.pop("WCTX_GROUPS", None)
                svc = GlobalMemoryService(config_dir=cfg_dir)

                # memory_context exposes accessible local vaults, hides restricted vaults behind count,
                # and lists remote vaults separately as REMOTE_READONLY.
                ctx = svc.tool_context({})
                reg_map = {r["id"]: r for r in ctx["registered_vaults"]}
                self.assertIn("eng-v", reg_map)
                self.assertTrue(reg_map["eng-v"]["writable"])
                self.assertNotIn("sens-v", reg_map)
                self.assertNotIn("bad-v", reg_map)
                self.assertNotIn("rem-v", reg_map)
                self.assertEqual(ctx["isolated_vaults_count"], 2)
                rem_map = {r["id"]: r for r in ctx.get("remote_vaults") or ()}
                self.assertIn("rem-v", rem_map)
                self.assertFalse(rem_map["rem-v"]["writable"])
                self.assertEqual(rem_map["rem-v"]["isolated_reason"], "REMOTE_READONLY")

                # Remote write/recall blocked with REMOTE_READONLY
                self.assertEqual(svc.tool_save({"vault": "rem-v", "text": "x"}).get("code"), "REMOTE_READONLY")
                self.assertEqual(svc.tool_recall({"vault": "rem-v", "query": "x"}).get("code"), "REMOTE_READONLY")

                # Corrupt vault.json -> POLICY_UNAVAILABLE
                self.assertEqual(svc.tool_save({"vault": "bad-v", "text": "x"}).get("code"), "POLICY_UNAVAILABLE")

                # Sensitive vault without WCTX_INTERNAL_MODEL=1 -> SENSITIVE_GUARD_REQUIRED
                self.assertEqual(
                    svc.tool_save({"vault": "sens-v", "text": "x"}).get("code"),
                    "SENSITIVE_GUARD_REQUIRED",
                )

                # Eng user saves errata anchored to eng/spec.md
                saved = svc.tool_save({
                    "vault": "eng-v",
                    "kind": "errata",
                    "text": "Torque spec corrected to 35 Nm for rail clamp",
                    "related_sources": ["sources/eng/spec.md"],
                })
                self.assertTrue(saved.get("saved"), saved)
                eng_id = saved["id"]

                # Eng user cannot overwrite or supersede HR note
                ov = svc.tool_save({
                    "vault": "eng-v",
                    "id": hr_note.note_id,
                    "text": "attempted overwrite",
                    "related_sources": ["sources/eng/spec.md"],
                })
                self.assertIn("error", ov)
                sup = svc.tool_save({
                    "vault": "eng-v",
                    "supersedes": hr_note.note_id,
                    "text": "attempted supersede",
                    "related_sources": ["sources/eng/spec.md"],
                })
                self.assertIn("error", sup)

                # Eng user cannot clear related_sources onto notes/* (not permitted for eng)
                clr = svc.tool_save({
                    "vault": "eng-v",
                    "id": eng_id,
                    "text": "Torque spec corrected to 35 Nm for rail clamp",
                    "related_sources": [],
                })
                self.assertIn("error", clr)

                # Near-duplicate of HR note must NOT auto-merge or leak into similar_existing
                dup = svc.tool_save({
                    "vault": "eng-v",
                    "kind": "errata",
                    "text": "HR payroll formula uses coefficient 42 for bonus payout",
                    "related_sources": ["sources/eng/spec.md"],
                })
                self.assertTrue(dup.get("saved"), dup)
                self.assertNotEqual(dup["id"], hr_note.note_id)
                sim_ids = [s.get("id") for s in (dup.get("similar_existing") or ())]
                self.assertNotIn(hr_note.note_id, sim_ids)

                # Eng user cannot forget HR note
                fgt_hr = svc.tool_forget({"vault": "eng-v", "id": hr_note.note_id})
                self.assertIn("error", fgt_hr)
                self.assertEqual(hr_store.get_note(hr_note.note_id).status, "active")

                # Explicit vault= lifts the 6-item cap in BOTH ids and query branches
                distinct_errata = [
                    "Calibration thermal drift compensation for infrared pantograph camera lens",
                    "Calibration laser triangulation baseline offset on roof scanner gantry",
                    "Calibration wheel encoder pulse ratio for mileage synchronization",
                    "Calibration accelerometer gravity bias on axlebox vibration probe",
                    "Calibration contact wire stagger zero-point on tunnel portal rig",
                    "Calibration ultrasonic thickness velocity factor for worn copper wire",
                    "Calibration high-voltage divider attenuation on traction substation tap",
                ]
                created_ids = [eng_id]
                for msg in distinct_errata:
                    res = svc.tool_save({
                        "vault": "eng-v",
                        "kind": "errata",
                        "text": msg,
                        "related_sources": ["sources/eng/spec.md"],
                    })
                    self.assertTrue(res.get("saved"), res)
                    self.assertEqual(res.get("action"), "created", res)
                    created_ids.append(res["id"])

                rec_ids = svc.tool_recall({"vault": "eng-v", "ids": created_ids, "limit": 20})
                self.assertEqual(len(rec_ids.get("vault_memories") or ()), 8)
                self.assertTrue(rec_ids["vault_memories"][0].get("related_sources"))

                rec_q = svc.tool_recall({"vault": "eng-v", "query": "Calibration", "limit": 10})
                self.assertGreaterEqual(len(rec_q.get("vault_memories") or ()), 7)

                # Recall does not leak HR note
                rec_hr = svc.tool_recall({"vault": "eng-v", "query": "payroll coefficient 42", "limit": 10})
                hr_ids = [m["id"] for m in (rec_hr.get("vault_memories") or ())]
                self.assertNotIn(hr_note.note_id, hr_ids)

                # Eng user can forget their own note
                self.assertTrue(svc.tool_forget({"vault": "eng-v", "id": eng_id}).get("archived"))

            # Without explicit groups -> ACL_GROUPS_REQUIRED
            with mock.patch.dict(os.environ, {"WCTX_USER": "nogroup_user"}, clear=False):
                os.environ.pop("WCTX_GROUPS", None)
                svc2 = GlobalMemoryService(config_dir=cfg_dir)
                self.assertEqual(
                    svc2.tool_recall({"vault": "eng-v", "query": "Calibration"}).get("code"),
                    "ACL_GROUPS_REQUIRED",
                )


class TestReadOnlyVaultErrataReader(unittest.TestCase):
    def test_sqlite_fast_path_sidecar_fallback_inode_swap_expiry_and_acl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vdir = Path(td) / "v"
            _make_vault(
                vdir,
                name="Errata Vault",
                docs={"eng/a.md": "doc a", "hr/b.md": "doc b"},
                acl={"eng": {"allow": ["sources/eng/*"]}},
            )
            cfg = VaultConfig.load(vdir, strict=True)
            pol = policy_for_vault(cfg)
            p_eng = Principal(uid="u1", groups=("eng",))
            store = MemoryStore(vdir, cfg=cfg)
            n_eng = store.remember("Voltage limit is 25kV", kind="errata", related_sources=["sources/eng/a.md"])
            n_hr = store.remember("HR bonus date moved", kind="errata", related_sources=["sources/hr/b.md"])
            future = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
            store.remember(
                "Temporary maintenance window note",
                kind="errata",
                related_sources=["sources/eng/a.md"],
                expires_at=future,
            )

            reader = ReadOnlyVaultErrataReader()
            sql_sig, cache_sig, _files = reader._scan_signatures(cfg.notes_root)
            db_path = cfg.notes_root / ".index" / "memory.sqlite"
            fast = reader._try_load_from_sqlite(cfg, db_path, sql_sig)
            self.assertIsNotNone(fast, "Expected ReadOnlyVaultErrataReader SQLite fast path to match MemoryEngine last_sync_sig")
            self.assertEqual(len(fast), 3)

            # Non-empty WAL sidecar forces fallback to .md
            wal = Path(f"{db_path}-wal")
            wal.write_bytes(b"pending")
            self.assertIsNone(reader._try_load_from_sqlite(cfg, db_path, sql_sig))
            wal.unlink()

            # Non-empty journal sidecar forces fallback to .md
            jrn = Path(f"{db_path}-journal")
            jrn.write_bytes(b"pending")
            self.assertIsNone(reader._try_load_from_sqlite(cfg, db_path, sql_sig))
            jrn.unlink()

            # Corrupt SQLite falls back cleanly to markdown
            orig_bytes = db_path.read_bytes()
            db_path.write_bytes(b"not a sqlite db")
            self.assertIsNone(reader._try_load_from_sqlite(cfg, db_path, sql_sig))
            matched = reader.match_errata_for_sources(
                cfg=cfg, retrieved_sources={"sources/eng/a.md", "sources/hr/b.md"}, policy=pol, principal=p_eng
            )
            self.assertIn("sources/eng/a.md", matched)
            self.assertNotIn("sources/hr/b.md", matched)
            self.assertEqual(len(matched["sources/eng/a.md"]), 2)
            db_path.write_bytes(orig_bytes)

            # Same-size, same-mtime inode swap invalidates cache_sig
            note_file = Path(n_eng.file_path)
            st_before = note_file.stat()
            old_text = note_file.read_text(encoding="utf-8")
            self.assertIn("25kV", old_text)
            new_text = old_text.replace("25kV", "27kV")
            self.assertEqual(len(old_text.encode("utf-8")), len(new_text.encode("utf-8")))
            tmp_swap = note_file.with_suffix(".swap")
            tmp_swap.write_text(new_text, encoding="utf-8")
            os.utime(tmp_swap, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
            os.replace(tmp_swap, note_file)
            _sql2, cache_sig2, _ = reader._scan_signatures(cfg.notes_root)
            self.assertNotEqual(cache_sig, cache_sig2)
            matched2 = reader.match_errata_for_sources(
                cfg=cfg, retrieved_sources={"sources/eng/a.md"}, policy=pol, principal=p_eng
            )
            texts = [n.text for n in matched2["sources/eng/a.md"]]
            self.assertTrue(any("27kV" in t for t in texts), texts)

            # Dynamic expires_at filtering even while cached
            time.sleep(2.15)
            matched3 = reader.match_errata_for_sources(
                cfg=cfg, retrieved_sources={"sources/eng/a.md"}, policy=pol, principal=p_eng
            )
            self.assertEqual(len(matched3["sources/eng/a.md"]), 1)
            self.assertEqual(matched3["sources/eng/a.md"][0].note_id, n_eng.note_id)
            self.assertNotIn(n_hr.note_id, [n.note_id for n in matched3["sources/eng/a.md"]])


class TestKBHubServiceAndBudget(unittest.TestCase):
    def test_discover_context_pool_mutex_hot_reload_fail_closed_and_jsonrpc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            v_rail = Path(td) / "v_rail"
            v_fin = Path(td) / "v_fin"
            v_sens = Path(td) / "v_sens"
            v_dup1 = Path(td) / "v_dup1"
            v_dup2 = Path(td) / "v_dup2"

            _make_vault(
                v_rail,
                name="弓网检测库",
                docs={"catenary.md": "# 弓网磨耗标准\n\n接触线最大磨耗阈值为 3.5mm，弓网受电弓检查周期 30 天。\n"},
                domain_profile={
                    "domain": "轨道交通弓网接触网智能检测与磨耗运维",
                    "entity_hints": ["接触线", "弓网", "磨耗", "受电弓"],
                },
            )
            store_rail = MemoryStore(v_rail)
            store_rail.remember(
                "勘误：2026 年起接触线磨耗告警阈值下调为 3.0mm。",
                kind="errata",
                related_sources=["sources/catenary.md"],
            )

            _make_vault(
                v_fin,
                name="财务制度",
                docs={"travel.md": "# 差旅报销制度\n\n高铁二等座按实际票据报销。\n"},
                domain_profile={
                    "domain": "公司财务报销与发票合规管理",
                    "entity_hints": ["差旅", "报销", "发票"],
                },
            )
            _make_vault(
                v_sens,
                name="核心薪资库",
                docs={"salary.md": "# 薪资结构\n\n机密。\n"},
                sensitive=True,
                llm_egress="only_local",
                domain_profile={"domain": "薪资机密档案", "entity_hints": ["薪资", "绩效"]},
            )
            _make_vault(v_dup1, name="项目资料", docs={"a.md": "项目一"}, domain_profile={"domain": "项目一"})
            _make_vault(v_dup2, name="项目资料", docs={"b.md": "项目二"}, domain_profile={"domain": "项目二"})

            console_vaults = [
                {"id": "rail", "name": "弓网检测库", "kind": "local", "path": str(v_rail)},
                {"id": "fin", "name": "财务制度", "kind": "local", "path": str(v_fin)},
                {"id": "sens", "name": "核心薪资库", "kind": "local", "path": str(v_sens), "sensitive": True, "llm_egress": "only_local"},
                {"id": "dup1", "name": "项目资料", "kind": "local", "path": str(v_dup1)},
                {"id": "dup2", "name": "项目资料", "kind": "local", "path": str(v_dup2)},
                {"id": "rem", "name": "远端库", "kind": "remote", "gateway_url": "http://127.0.0.1:19999", "cached_vault_llm_egress": "allow"},
            ]
            _write_console(cfg_dir, console_vaults)

            with mock.patch.dict(os.environ, {"WCTX_USER": "tester", "WCTX_INTERNAL_MODEL": "1"}, clear=False):
                hub = KBHubService(config_dir=cfg_dir, start_reaper=False)
                try:
                    # 1. kb_discover isolates sensitive by default
                    d_pub = hub.tool_discover({"query": "弓网 接触线 磨耗"})
                    self.assertEqual(d_pub["isolated_vaults_count"], 1)
                    self.assertEqual(d_pub["vaults"][0]["id"], "rail")
                    self.assertNotIn("sens", [v["id"] for v in d_pub["vaults"]])

                    d_all = hub.tool_discover({"query": "薪资", "include_sensitive": True})
                    self.assertEqual(d_all["isolated_vaults_count"], 0)
                    self.assertEqual(d_all["vaults"][0]["id"], "sens")

                    # 2. kb_context auto-route hits rail, includes errata_pins, zero memory broker fusion
                    ctx = hub.tool_context({"question": "弓网接触线最大磨耗阈值是多少？"})
                    self.assertEqual(ctx["route_status"], "ok")
                    self.assertEqual(ctx["vaults"], ["rail"])
                    self.assertGreaterEqual(ctx["errata_pin_count"], 1)
                    self.assertEqual(ctx["memory_count"], ctx["errata_pin_count"])
                    for abs_key in ("memory_hits", "federated_memory_hits", "standalone_notes", "memory_covered_concepts"):
                        self.assertFalse(ctx.get(abs_key), f"{abs_key} must be absent/empty on wiki-kb")
                    self.assertTrue(all(h.get("vault") == "rail" for h in ctx["primary_hits"]))
                    self.assertIn("3.0mm", ctx["context_markdown"])

                    # 3. Low-confidence query -> needs_selection
                    ns = hub.tool_context({"question": "zxqjv 毫无关联的火星天气"})
                    self.assertEqual(ns["route_status"], "needs_selection")

                    # 4. Ambiguous explicit vault name -> AMBIGUOUS_VAULT
                    amb = hub.tool_context({"question": "测试", "vaults": ["项目资料"]})
                    self.assertEqual(amb.get("code"), "AMBIGUOUS_VAULT")
                    self.assertCountEqual(amb.get("candidates") or [], ["dup1", "dup2"])

                    # 5. Pool mutex: local sensitive + remote -> POOL_ISOLATION
                    mix = hub.tool_context({"question": "薪资", "vaults": ["sens", "rem"]})
                    self.assertEqual(mix.get("code"), "POOL_ISOLATION")
                    self.assertTrue(mix.get("force_omit_query"))

                    # 6. Hot reload on console.json adds a new vault
                    v_new = Path(td) / "v_new"
                    _make_vault(v_new, name="运维手册", docs={"ops.md": "重启步骤：先停后启。"}, domain_profile={"domain": "服务器运维"})
                    console_vaults.append({"id": "ops", "name": "运维手册", "kind": "local", "path": str(v_new)})
                    _write_console(cfg_dir, console_vaults)
                    st_ops = hub.tool_status({"vault": "ops"})
                    self.assertEqual(st_ops["id"], "ops")
                    self.assertTrue(st_ops["ready"])

                    # 7. Fail-closed on vault.json corruption: old handle retired, no LKG retained
                    (v_rail / "vault.json").write_text("{corrupt!", encoding="utf-8")
                    bad = hub.tool_context({"question": "磨耗", "vaults": ["rail"]})
                    self.assertEqual(bad.get("code"), "POLICY_UNAVAILABLE")
                    st_hub = hub.tool_status({})
                    self.assertNotIn("rail", st_hub["loaded_vaults"])
                    self.assertGreaterEqual(st_hub["retired_handles"], 1)
                    self.assertEqual(st_hub["policy_blocks"].get("rail"), "POLICY_UNAVAILABLE")

                    # 8. JSON-RPC round-trip
                    init_resp = hub.handle_jsonrpc_message(
                        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
                    )
                    self.assertEqual(init_resp["result"]["serverInfo"]["name"], "wiki-kb")
                    list_resp = hub.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                    self.assertEqual(len(list_resp["result"]["tools"]), 7)
                    call_ok = hub.handle_jsonrpc_message(
                        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "kb_status", "arguments": {}}}
                    )
                    self.assertFalse(call_ok["result"]["isError"])
                    call_bad = hub.handle_jsonrpc_message(
                        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "wiki_remember", "arguments": {"text": "no"}}}
                    )
                    self.assertTrue(call_bad["result"]["isError"])
                    self.assertIsNone(
                        hub.handle_jsonrpc_message({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 99}})
                    )
                finally:
                    hub.close()

    def test_budget_tiering_shrink_idle_and_reaper_protects_inflight(self) -> None:
        b_norm = GlobalSQLiteBudget(soft_nofile=1024)
        self.assertEqual((b_norm.tier, b_norm.total_budget), ("normal", 64))
        b_cons = GlobalSQLiteBudget(soft_nofile=256)
        self.assertEqual((b_cons.tier, b_cons.total_budget), ("constrained", 32))
        b_min = GlobalSQLiteBudget(soft_nofile=64)
        self.assertEqual((b_min.tier, b_min.total_budget), ("minimal", 8))

        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            vdir = Path(td) / "v"
            _make_vault(vdir, name="BudgetVault", docs={"a.md": "alpha beta gamma"})
            _write_console(cfg_dir, [{"id": "bv", "name": "BudgetVault", "kind": "local", "path": str(vdir)}])
            hub = KBHubService(config_dir=cfg_dir, sqlite_budget=b_norm, start_reaper=False)
            try:
                res, is_err = hub.tool_search({"vault": "bv", "query": "alpha"})
                self.assertFalse(is_err, res)
                ent = hub.registry.reload_if_needed()[0]["bv"]
                handle, _prin, _pmeta, err_c, _ = hub._acquire_local_handle(ent)
                self.assertEqual(err_c, "")
                assert handle is not None
                # Move handle into _retired while still in-flight
                with hub._handle_lock:
                    hub._retire_handle_locked("bv")
                    handle.retired_at = time.monotonic() - 120.0
                # Reaper must NOT close while in_flight > 0
                closed_during = hub.run_reaper_once(pressure=True)
                self.assertEqual(closed_during, 0)
                self.assertEqual(handle.in_flight(), 1)
                # shrink_idle drops idle pooled sqlite connections cleanly
                handle.shrink_idle(0)
                # Once released, reaper closes the retired handle
                handle.release()
                closed_after = hub.run_reaper_once(pressure=True)
                self.assertEqual(closed_after, 1)
            finally:
                hub.close()
        self.assertEqual(b_norm.stats()["in_use"], 0)


if __name__ == "__main__":
    unittest.main()
