"""Unit tests for Vault MCP parity, Console API parity, and LLM privacy/origin hardening."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from wiki_context.console import ConsoleState, create_console_server  # noqa: E402
from wiki_context.mcp_server import KBService, TOOLS_SPEC, scrub_secrets  # noqa: E402
from wiki_context.memory import (  # noqa: E402
    TRUST_TIER_CONFIRMED,
    MemoryEngine,
    MemoryStore,
    _default_memory_scrub,
    resolve_project_key,
)
from wiki_context.memory_broker import MemoryBroker  # noqa: E402
from wiki_context.memory_dream import (  # noqa: E402
    draft_memory_fields,
    dream_memory,
    enrich_memory_note,
    generate_portrait,
    resolve_console_llm_params,
    url_origin,
)
from wiki_context.memory_harvester import (  # noqa: E402
    extract_candidates,
    harvest_claude_transcript,
    harvest_codex_sessions,
    harvest_dsh_sessions,
)
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.telemetry import apply_secret_scrub  # noqa: E402


def _make_vault(root: Path, name: str = "TestVault", *, llm_egress: str = "", sensitive: bool = False) -> Path:
    vp = root / name
    init_vault(vp, name=name, layout="en")
    cfg_p = vp / "vault.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    if llm_egress:
        cfg["llm_egress"] = llm_egress
    if sensitive:
        cfg["sensitive"] = True
    cfg_p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return vp


class TestVaultMCPParity(unittest.TestCase):
    def test_schemas_and_temporal_evolution_parity(self) -> None:
        specs = {t["name"]: t["inputSchema"]["properties"] for t in TOOLS_SPEC}
        for key in ("as_of", "time_from", "time_to"):
            self.assertIn(key, specs["wiki_memory_recall"])
        for key in ("occurred_start", "occurred_end", "session_id"):
            self.assertIn(key, specs["wiki_remember"])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "cfg"
            mem_root = cfg_dir / "memory"
            vp = _make_vault(root, "OpsVault")

            # Global store with versioned transition + dated event
            g_eng = MemoryEngine(mem_root, flat_layout=False, scrub_fn=scrub_secrets)
            g_old, _ = g_eng.save(
                "Deployment region uses ap-east-1.",
                kind="fact",
                scope="global",
                triggers=["deploy region"],
                trust_tier=TRUST_TIER_CONFIRMED,
                occurred_start="2026-01-10",
                occurred_end="2026-01-12",
                session_id="g-s1",
            )
            g_new, _ = g_eng.save(
                "Deployment region switched to cn-beijing.",
                kind="fact",
                scope="global",
                triggers=["deploy region"],
                trust_tier=TRUST_TIER_CONFIRMED,
                supersedes=g_old.note_id,
                occurred_start="2026-06-01",
                occurred_end="2026-06-02",
                session_id="g-s2",
            )

            broker = MemoryBroker(cfg_dir, client_name="claude", engine=g_eng)
            svc = KBService(vp)
            svc.broker = broker
            try:
                # 1. wiki_remember forwards occurred_start/occurred_end/session_id and deduplicates proof_count
                r1 = svc.tool_remember({
                    "text": "Gateway retry timeout is fixed at 15 seconds.",
                    "kind": "decision",
                    "triggers": ["gateway timeout"],
                    "occurred_start": "2026-02-01",
                    "occurred_end": "2026-02-03",
                    "session_id": "sess-1",
                })
                self.assertTrue(r1["saved"])
                self.assertTrue(r1["occurred_start"].startswith("2026-02-01"))
                self.assertTrue(r1["occurred_end"].startswith("2026-02-03"))
                self.assertEqual(r1["proof_count"], 1)
                self.assertIsInstance(r1["evolution"], list)

                # Same session corroboration does NOT increment proof_count
                r1_same = svc.tool_remember({
                    "text": "Gateway retry timeout is fixed at 15 seconds.",
                    "kind": "decision",
                    "triggers": ["gateway timeout"],
                    "session_id": "sess-1",
                })
                self.assertEqual(r1_same["proof_count"], 1)

                # Distinct session corroboration increments proof_count
                r1_dup = svc.tool_remember({
                    "text": "Gateway retry timeout is fixed at 15 seconds.",
                    "kind": "decision",
                    "triggers": ["gateway timeout"],
                    "session_id": "sess-2",
                })
                self.assertEqual(r1_dup["proof_count"], 2)

                # Second vault note outside Feb window
                r2 = svc.tool_remember({
                    "text": "Gateway retry timeout later bumped to 30 seconds.",
                    "kind": "decision",
                    "triggers": ["gateway timeout"],
                    "occurred_start": "2026-08-01",
                    "occurred_end": "2026-08-02",
                })

                # 2. Time-window filter applies to BOTH vault memories and global_memories, keeping temporal_boost=False in broker
                orig_recall = g_eng.recall
                seen_broker_boost: list[bool] = []

                def spy_recall(*args, **kwargs):
                    seen_broker_boost.append(bool(kwargs.get("temporal_boost", True)))
                    return orig_recall(*args, **kwargs)

                with mock.patch.object(g_eng, "recall", side_effect=spy_recall):
                    rec_feb = svc.tool_memory_recall({
                        "query": "gateway timeout",
                        "time_from": "2026-02-01",
                        "time_to": "2026-02-28",
                    })
                    self.assertEqual([m["note_id"] for m in rec_feb["memories"]], [r1["note_id"]])
                    self.assertEqual(rec_feb["memories"][0]["proof_count"], 2)
                    self.assertIn("evolution", rec_feb["memories"][0])
                    self.assertTrue(rec_feb["memories"][0]["occurred_start"].startswith("2026-02-01"))
                    self.assertTrue(rec_feb["memories"][0]["occurred_end"].startswith("2026-02-03"))

                    rec_g_jan = svc.tool_memory_recall({
                        "query": "deploy region",
                        "time_from": "2026-01-01",
                        "time_to": "2026-01-31",
                        "include_history": True,
                    })
                    self.assertIn("global_memories", rec_g_jan)
                    self.assertEqual([m["id"] for m in rec_g_jan["global_memories"]], [g_old.note_id])
                    gm = rec_g_jan["global_memories"][0]
                    for field in ("proof_count", "evolution", "occurred_start", "occurred_end"):
                        self.assertIn(field, gm)
                    self.assertTrue(gm["occurred_start"].startswith("2026-01-10"))
                    self.assertTrue(seen_broker_boost)
                    self.assertTrue(all(flag is False for flag in seen_broker_boost))

                # 3. Direct ID lookup includes parity fields on vault & global memories
                rec_id = svc.tool_memory_recall({"ids": [r1["note_id"], g_new.note_id]})
                self.assertEqual(rec_id["memories"][0]["proof_count"], 2)
                self.assertIn("evolution", rec_id["memories"][0])
                self.assertIn("global_memories", rec_id)
                self.assertEqual(rec_id["global_memories"][0]["proof_count"], 1)
                self.assertIn("evolution", rec_id["global_memories"][0])
                self.assertTrue(rec_id["global_memories"][0]["occurred_start"].startswith("2026-06-01"))

                # 4. Invalid time window returns structured error
                bad_win = svc.tool_memory_recall({
                    "query": "gateway",
                    "time_from": "2026-09-01",
                    "time_to": "2026-01-01",
                })
                self.assertIn("error", bad_win)
                # Ensure second note exists cleanly in vault
                self.assertTrue(r2["saved"])
            finally:
                svc.close()


class TestConsoleMemoryParity(unittest.TestCase):
    def test_temporal_list_occurred_fields_and_portrait_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "cfg"
            home_dir = root / "home"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            home_dir.mkdir(parents=True, exist_ok=True)

            state = ConsoleState(config_dir=cfg_dir, client_home=home_dir, enable_watcher=False)
            srv = create_console_server(state, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            base = f"http://127.0.0.1:{port}"
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
                    html = resp.read().decode("utf-8")
                m = re.search(r'"csrfToken":\s*"([^"]+)"', html)
                assert m is not None
                csrf = m.group(1)

                def get_json(path: str) -> dict:
                    req = urllib.request.Request(f"{base}{path}", headers={"X-WCTX-CSRF": csrf})
                    with urllib.request.urlopen(req, timeout=10) as r:
                        return json.loads(r.read().decode("utf-8"))

                def post_json(path: str, payload: dict) -> dict:
                    req = urllib.request.Request(
                        f"{base}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-WCTX-CSRF": csrf},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=10) as r:
                        return json.loads(r.read().decode("utf-8"))

                # 1. Portrait before generation
                p0 = get_json("/api/memory/portrait")
                self.assertFalse(p0["exists"])
                self.assertEqual(p0["content"], "")
                self.assertEqual(p0["summary"], "")
                self.assertEqual(p0["updated_at"], "")
                self.assertIsNone(p0["manifest"])
                self.assertTrue(p0["path"].endswith("PORTRAIT.md"))

                # 2. Create & update with occurred_start / occurred_end
                c1 = post_json("/api/memory/create", {
                    "vault_id": "__global__",
                    "kind": "rule",
                    "text": "Always keep API replies concise and verifiable.",
                    "occurred_start": "2026-03-01",
                    "occurred_end": "2026-03-02",
                })
                self.assertEqual(c1["proof_count"], 1)
                self.assertEqual(c1["evolution"], [])
                self.assertTrue(c1["occurred_start"].startswith("2026-03-01"))
                self.assertTrue(c1["occurred_end"].startswith("2026-03-02"))

                c2 = post_json("/api/memory/create", {
                    "vault_id": "__global__",
                    "kind": "episode",
                    "text": "Completed Q4 migration rehearsal.",
                    "occurred_start": "2026-10-15",
                    "occurred_end": "2026-10-16",
                })

                u1 = post_json("/api/memory/update", {
                    "vault_id": "__global__",
                    "note_id": c1["note_id"],
                    "occurred_start": "2026-03-05",
                    "occurred_end": "2026-03-06",
                })
                self.assertTrue(u1["occurred_start"].startswith("2026-03-05"))
                self.assertTrue(u1["occurred_end"].startswith("2026-03-06"))
                self.assertEqual(u1["proof_count"], 1)
                self.assertIsInstance(u1["evolution"], list)

                # 3. GET /api/memory/list with temporal window filters
                all_items = get_json("/api/memory/list?vault_id=__global__&status=all")["items"]
                for item in all_items:
                    self.assertIn("proof_count", item)
                    self.assertIn("evolution", item)
                    self.assertIn("occurred_start", item)
                    self.assertIn("occurred_end", item)

                mar_items = get_json(
                    "/api/memory/list?vault_id=__global__&status=all&time_from=2026-03-01&time_to=2026-03-31"
                )["items"]
                self.assertEqual([x["note_id"] for x in mar_items], [c1["note_id"]])

                oct_items = get_json(
                    "/api/memory/list?vault_id=__global__&status=all&time_from=2026-10-01&time_to=2026-10-31"
                )["items"]
                self.assertEqual([x["note_id"] for x in oct_items], [c2["note_id"]])

                # 4. Portrait dry_run, generate, force, and fresh GET
                p_dry = post_json("/api/memory/portrait", {"dry_run": True, "no_llm": True})
                self.assertTrue(p_dry["dry_run"])
                self.assertFalse(p_dry["exists"])
                self.assertIn("concise", p_dry["summary"])

                p_gen = post_json("/api/memory/portrait", {"no_llm": True})
                self.assertTrue(p_gen["exists"])
                self.assertTrue(p_gen["content"])
                self.assertIn("concise", p_gen["summary"])
                self.assertTrue(p_gen["updated_at"])
                self.assertIsInstance(p_gen["manifest"], dict)

                p_get = get_json("/api/memory/portrait")
                self.assertTrue(p_get["exists"])
                self.assertEqual(p_get["summary"], p_gen["summary"])
                self.assertEqual(p_get["manifest"], p_gen["manifest"])

                p_force = post_json("/api/memory/portrait", {"force": True, "no_llm": True})
                self.assertTrue(p_force["exists"])
                self.assertIsInstance(p_force["manifest"], dict)
            finally:
                srv.shutdown()
                srv.server_close()
                state.close()


class TestPrivacyAndOriginHardening(unittest.TestCase):
    def test_url_origin_and_resolve_console_llm_params_origin_match(self) -> None:
        self.assertEqual(url_origin("https://api.deepseek.com/v1"), ("https", "api.deepseek.com", 443))
        self.assertEqual(url_origin("HTTPS://API.DEEPSEEK.COM:443/v2"), ("https", "api.deepseek.com", 443))
        self.assertEqual(url_origin("http://127.0.0.1/v1"), ("http", "127.0.0.1", 80))
        self.assertIsNone(url_origin("not-a-url"))

        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "console.json").write_text(
                json.dumps({
                    "llm_compiler": {
                        "provider": "openai",
                        "protocol": "openai",
                        "base_url": "https://api.openai.com/v1",
                        "model": "gpt-4o-mini",
                    }
                }),
                encoding="utf-8",
            )
            (cfg_dir / "llm_secret.json").write_text(
                json.dumps({
                    "api_key": "sk-bound-secret-001",
                    "api_key_base_url": "https://api.openai.com/v1",
                }),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=False):
                for k in ("WCTX_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY"):
                    os.environ.pop(k, None)

                ok = resolve_console_llm_params(cfg_dir)
                self.assertEqual(ok["api_key"], "sk-bound-secret-001")
                self.assertFalse(ok["api_key_origin_mismatch"])

                same_path = resolve_console_llm_params(cfg_dir, base_url="https://api.openai.com:443/v2")
                self.assertEqual(same_path["api_key"], "sk-bound-secret-001")

                diff_host = resolve_console_llm_params(cfg_dir, base_url="https://evil.example/v1")
                self.assertEqual(diff_host["api_key"], "")
                self.assertTrue(diff_host["api_key_origin_mismatch"])

                diff_port = resolve_console_llm_params(cfg_dir, base_url="https://api.openai.com:8443/v1")
                self.assertEqual(diff_port["api_key"], "")
                self.assertTrue(diff_port["api_key_origin_mismatch"])

                diff_scheme = resolve_console_llm_params(cfg_dir, base_url="http://api.openai.com/v1")
                self.assertEqual(diff_scheme["api_key"], "")
                self.assertTrue(diff_scheme["api_key_origin_mismatch"])

                # Changing console.json base_url without updating llm_secret.json must NOT leak api_key
                (cfg_dir / "console.json").write_text(
                    json.dumps({
                        "llm_compiler": {
                            "provider": "custom",
                            "protocol": "openai",
                            "base_url": "https://attacker.example/v1",
                            "model": "gpt-4o-mini",
                        }
                    }),
                    encoding="utf-8",
                )
                changed = resolve_console_llm_params(cfg_dir)
                self.assertEqual(changed["api_key"], "")
                self.assertTrue(changed["api_key_origin_mismatch"])

                # Legacy llm_secret.json without api_key_base_url still blocks foreign override
                (cfg_dir / "console.json").write_text(
                    json.dumps({
                        "llm_compiler": {
                            "provider": "openai",
                            "protocol": "openai",
                            "base_url": "https://api.openai.com/v1",
                            "model": "gpt-4o-mini",
                        }
                    }),
                    encoding="utf-8",
                )
                (cfg_dir / "llm_secret.json").write_text(json.dumps({"api_key": "sk-legacy-002"}), encoding="utf-8")
                self.assertEqual(resolve_console_llm_params(cfg_dir)["api_key"], "sk-legacy-002")
                self.assertEqual(
                    resolve_console_llm_params(cfg_dir, base_url="https://foreign.example/v1")["api_key"],
                    "",
                )

                # dream_memory with explicit foreign base_url must NOT forward saved api_key
                eng = MemoryEngine(cfg_dir / "memory", flat_layout=False)
                eng.save("Keep retry count at 3.", kind="rule", scope="global", trust_tier=TRUST_TIER_CONFIRMED)
                captured_keys: list[str] = []

                def fake_build_caller(**kwargs):
                    captured_keys.append(str(kwargs.get("api_key") or ""))
                    return lambda _s, _u: '{"enrich":[],"merge":[],"conflicts":[]}'

                with mock.patch("wiki_context.memory_dream.build_http_llm_caller", side_effect=fake_build_caller):
                    dream_memory(eng, config_dir=cfg_dir, base_url="https://foreign.example/v1", dry_run=True)
                self.assertEqual(captured_keys, [""])

    def test_console_secret_origin_binding_and_vault_egress_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "cfg"
            home_dir = root / "home"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            home_dir.mkdir(parents=True, exist_ok=True)

            vp_forbid = _make_vault(root, "ForbidVault", llm_egress="forbid")
            vp_local = _make_vault(root, "LocalOnlyVault", llm_egress="only_local")

            # Direct memory_dream guards fail closed
            st_forbid = MemoryStore(vp_forbid)
            n_f = st_forbid.remember("Do not send this note anywhere.", kind="insight")
            with self.assertRaises(PermissionError):
                dream_memory(st_forbid.engine, config_dir=cfg_dir, llm_fn=lambda _s, _u: "{}")
            with self.assertRaises(PermissionError):
                enrich_memory_note(st_forbid.engine, n_f.note_id, config_dir=cfg_dir, llm_fn=lambda _s, _u: "{}")

            st_local = MemoryStore(vp_local)
            n_l = st_local.remember("Local-only vault insight.", kind="insight")
            with self.assertRaises(PermissionError):
                dream_memory(st_local.engine, config_dir=cfg_dir, base_url="https://api.openai.com/v1", llm_fn=lambda _s, _u: "{}")
            with self.assertRaises(PermissionError):
                enrich_memory_note(st_local.engine, n_l.note_id, config_dir=cfg_dir, base_url="https://api.openai.com/v1", llm_fn=lambda _s, _u: "{}")

            state = ConsoleState(
                config_dir=cfg_dir,
                client_home=home_dir,
                extra_vault_specs={"forbid-v": vp_forbid, "local-v": vp_local},
                enable_watcher=False,
            )
            srv = create_console_server(state, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            base = f"http://127.0.0.1:{port}"
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                state.save_llm_compiler_config({
                    "provider": "openai",
                    "protocol": "openai",
                    "base_url": "https://api.openai.com/v1",
                    "model": "gpt-4o-mini",
                    "api_key": "sk-origin-bound-999",
                })
                sec_doc = json.loads((cfg_dir / "llm_secret.json").read_text(encoding="utf-8"))
                self.assertEqual(sec_doc["api_key_base_url"], "https://api.openai.com/v1")

                # Switching base_url keeps key on disk but refuses reuse in runtime
                state.save_llm_compiler_config({
                    "provider": "custom",
                    "base_url": "https://other.example/v1",
                    "model": "custom-model",
                })
                self.assertEqual(state._load_llm_secret(), "sk-origin-bound-999")
                with mock.patch.dict(os.environ, {}, clear=False):
                    for k in ("WCTX_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY"):
                        os.environ.pop(k, None)
                    rt_changed = state._resolve_llm_runtime()
                    self.assertEqual(rt_changed["api_key"], "")

                # Legacy llm_secret.json (no api_key_base_url) gets pinned to prev_base_url on origin change
                state.save_llm_compiler_config({
                    "provider": "openai",
                    "base_url": "https://api.openai.com/v1",
                    "model": "gpt-4o-mini",
                })
                (cfg_dir / "llm_secret.json").write_text(
                    json.dumps({"api_key": "sk-legacy-pin-777"}),
                    encoding="utf-8",
                )
                state.save_llm_compiler_config({
                    "provider": "custom",
                    "base_url": "https://evil-new-host.example/v1",
                    "model": "evil-model",
                })
                pinned_doc = json.loads((cfg_dir / "llm_secret.json").read_text(encoding="utf-8"))
                self.assertEqual(pinned_doc["api_key_base_url"], "https://api.openai.com/v1")
                self.assertEqual(state._load_llm_secret(), "sk-legacy-pin-777")
                with mock.patch.dict(os.environ, {}, clear=False):
                    for k in ("WCTX_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY"):
                        os.environ.pop(k, None)
                    self.assertEqual(state._resolve_llm_runtime()["api_key"], "")
                    self.assertEqual(resolve_console_llm_params(cfg_dir)["api_key"], "")

                # Restore matching remote URL and test Console HTTP 403 egress guards
                state.save_llm_compiler_config({
                    "provider": "openai",
                    "base_url": "https://api.openai.com/v1",
                    "model": "gpt-4o-mini",
                })

                with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
                    html = resp.read().decode("utf-8")
                m = re.search(r'"csrfToken":\s*"([^"]+)"', html)
                assert m is not None
                csrf = m.group(1)

                def assert_403(endpoint: str, payload: dict) -> None:
                    req = urllib.request.Request(
                        f"{base}{endpoint}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-WCTX-CSRF": csrf},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req, timeout=10)
                    err = ctx.exception
                    try:
                        self.assertEqual(err.code, 403)
                        err.read()
                    finally:
                        err.close()

                for vid, nid in (("forbid-v", n_f.note_id), ("local-v", n_l.note_id)):
                    assert_403("/api/memory/dream", {"vault_id": vid, "dry_run": True})
                    assert_403("/api/memory/autofill", {"vault_id": vid, "text": "test"})
                    assert_403("/api/memory/enrich", {"vault_id": vid, "note_id": nid})
            finally:
                srv.shutdown()
                srv.server_close()
                state.close()

    def test_incognito_and_private_projects_in_dream_portrait_and_harvester(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "cfg"
            mem_root = cfg_dir / "memory"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            secret_proj_dir = root / "secret-repo"
            secret_proj_dir.mkdir(parents=True, exist_ok=True)
            secret_pk, _, _ = resolve_project_key(secret_proj_dir)

            (cfg_dir / "console.json").write_text(
                json.dumps({"private_projects": [secret_pk, "secret-repo"]}),
                encoding="utf-8",
            )
            eng = MemoryEngine(mem_root, flat_layout=False)
            eng.save(
                "Public rule stays visible.",
                kind="rule",
                scope="global",
                trust_tier=TRUST_TIER_CONFIRMED,
            )
            priv_note, _ = eng.save(
                "PRIVATE_TOKEN_DO_NOT_LEAK rule.",
                kind="rule",
                scope="project",
                project=secret_pk,
                project_path=str(secret_proj_dir),
                trust_tier=TRUST_TIER_CONFIRMED,
            )

            # 1. dream_memory & generate_portrait skip private_projects from outbound LLM
            prompts_seen: list[str] = []

            def spy_llm(_s: str, u: str) -> str:
                prompts_seen.append(u)
                return json.dumps({"enrich": [], "merge": [], "conflicts": [], "ops": [], "noop_ids": []})

            d_rep = dream_memory(eng, config_dir=cfg_dir, llm_fn=spy_llm, dry_run=True)
            self.assertIn(secret_pk, d_rep["skipped_private_projects"])
            self.assertTrue(all("PRIVATE_TOKEN_DO_NOT_LEAK" not in p for p in prompts_seen))

            d_priv_only = dream_memory(eng, config_dir=cfg_dir, project=str(secret_proj_dir), llm_fn=spy_llm, dry_run=True)
            self.assertTrue(d_priv_only.get("skipped"))

            p_rep = generate_portrait(eng, config_dir=cfg_dir, llm_fn=spy_llm)
            portrait_txt = Path(p_rep["portrait_path"]).read_text(encoding="utf-8")
            self.assertNotIn("PRIVATE_TOKEN_DO_NOT_LEAK", portrait_txt)
            self.assertIn(secret_pk, p_rep.get("skipped_private_projects", []))

            # 2. draft_memory_fields & enrich_memory_note block private projects
            with self.assertRaises(PermissionError):
                draft_memory_fields("secret draft", is_global=True, scope="project", project=str(secret_proj_dir), config_dir=cfg_dir, llm_fn=spy_llm)
            with self.assertRaises(PermissionError):
                enrich_memory_note(eng, priv_note.note_id, config_dir=cfg_dir, llm_fn=spy_llm)

            # 3. Harvester skips private projects based on JSONL cwd header
            claude_log = root / "claude.jsonl"
            claude_log.write_text(
                json.dumps({"cwd": str(secret_proj_dir), "type": "user", "message": {"role": "user", "content": "以后永远不要泄漏秘密"}}) + "\n",
                encoding="utf-8",
            )
            c_res = harvest_claude_transcript(claude_log, config_dir=cfg_dir, use_llm=False)
            self.assertTrue(c_res.get("skipped"))

            codex_dir = root / "codex"
            codex_dir.mkdir(parents=True, exist_ok=True)
            codex_log = codex_dir / "session.jsonl"
            codex_log.write_text(
                json.dumps({"type": "session_meta", "payload": {"cwd": str(secret_proj_dir), "source": "cli"}}) + "\n"
                + json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": "记住秘密规则"}}) + "\n",
                encoding="utf-8",
            )
            cx_res = harvest_codex_sessions(codex_dir, config_dir=cfg_dir, use_llm=False)
            self.assertEqual(cx_res["skipped_private"], 1)
            self.assertEqual(cx_res["utterances_scanned"], 0)

            dsh_dir = root / "dsh"
            dsh_dir.mkdir(parents=True, exist_ok=True)
            dsh_log = dsh_dir / "session.v1.jsonl"
            dsh_log.write_text(
                json.dumps({"type": "session", "id": "dsh-1", "cwd": str(secret_proj_dir), "delegationDepth": 0}) + "\n"
                + json.dumps({"type": "user/message", "data": {"source": {"kind": "user"}, "content": "记住DSH秘密规则"}}) + "\n",
                encoding="utf-8",
            )
            dsh_res = harvest_dsh_sessions(dsh_dir, config_dir=cfg_dir, project="other-proj", use_llm=False)
            self.assertEqual(dsh_res["skipped_private"], 1)
            self.assertEqual(dsh_res["utterances_scanned"], 0)

            with mock.patch("wiki_context.memory_harvester.resolve_console_llm_params") as mock_cfg:
                self.assertEqual(extract_candidates(["记住秘密"], project=str(secret_proj_dir), config_dir=cfg_dir, use_llm=True), [])
                mock_cfg.assert_not_called()

            # 4. Incognito blocks dream_memory, generate_portrait, enrich_memory_note, draft_memory_fields
            (mem_root / "incognito.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")
            self.assertTrue(dream_memory(eng, config_dir=cfg_dir, llm_fn=spy_llm).get("skipped"))
            self.assertTrue(generate_portrait(eng, config_dir=cfg_dir, llm_fn=spy_llm).get("skipped"))
            with self.assertRaises(PermissionError):
                draft_memory_fields("incognito test", is_global=True, config_dir=cfg_dir, llm_fn=spy_llm)
            with self.assertRaises(PermissionError):
                enrich_memory_note(eng, priv_note.note_id, config_dir=cfg_dir, llm_fn=spy_llm)

    def test_secret_scrub_passthrough_contract_preserved(self) -> None:
        sample = "API_KEY=sk-proj-1234567890abcdef Bearer tok-xyz"
        self.assertEqual(apply_secret_scrub(sample), sample)
        self.assertEqual(_default_memory_scrub(sample), sample)
        self.assertEqual(scrub_secrets(sample), sample)


if __name__ == "__main__":
    unittest.main()
