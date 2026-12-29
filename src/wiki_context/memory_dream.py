"""Sleep-Time Memory Consolidation (`wctx memory dream`).

Inspired by Claude Code AutoDream / Letta Sleep-Time Compute / Karpathy Wiki Lint:
1. Runs zero-LLM mechanical lint first (TTL expiration, SQLite FTS5 sync).
2. Partitions active memories by `(scope, project)` bucket so projects never cross-contaminate.
3. Uses configured LLM (reusing `~/.wiki-context/console.json` + `llm_secret.json` or explicit CLI args)
   to perform three non-destructive operations:
   - `enrich`: populate missing `triggers` ("举一反三" colloquial aliases), `entities`, and `tags`;
   - `merge`: consolidate duplicate/fragmented notes (or distill stale episodes) into a denser note,
     marking originals `status="superseded"` (or `consolidated`) while preserving `.md` audit history;
   - `conflicts`: surface contradictory memories for review.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .compiler import LLMCallable, LLM_PROVIDER_PRESETS, build_http_llm_caller, is_local_llm_url
from .config import assert_vault_llm_allowed
from .mcp_server import scrub_secrets
from .memory import (
    CORE_MEMORY_KINDS,
    TRUST_TIER_CONFIRMED,
    VALID_MEMORY_KINDS,
    MemoryEngine,
    MemoryNote,
    _clean_str_list,
    _is_expired,
    _iso_utc,
    _utc_now,
    is_project_private,
    load_privacy_policy,
    note_file_sha256,
    resolve_project_key,
)
from .net import resolve_llm_api_key
from .state_lock import atomic_write_text, file_lock
from .time_utils import parse_iso_epoch, to_shanghai_iso

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.I)

GLOBAL_AUTOFILL_KINDS: tuple[str, ...] = (
    "preference",
    "rule",
    "profile",
    "fact",
    "procedure",
    "reference",
    "episode",
)
VAULT_AUTOFILL_KINDS: tuple[str, ...] = (
    "errata",
    "insight",
    "decision",
    "glossary",
    "procedure",
)


def url_origin(url: str) -> tuple[str, str, int] | None:
    """Return canonical ``(scheme, host, port)`` for an HTTP(S) URL, or ``None`` if invalid."""
    raw = (url or "").strip()
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    if scheme not in {"http", "https"} or not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, host, port)


def _infer_privacy_config_dir(engine: MemoryEngine, config_dir: Path | str | None) -> Path | str | None:
    if config_dir is not None:
        return config_dir
    if not engine.flat_layout and (engine.root_dir.parent / "console.json").is_file():
        return engine.root_dir.parent
    return None


def resolve_console_llm_params(
    config_dir: Path | str | None = None,
    *,
    base_url: str | None = None,
) -> dict[str, Any]:
    """Read LLM configuration from `~/.wiki-context/console.json` + `llm_secret.json` + env.

    Verifies exact ``(scheme, host, port)`` origin match before reusing
    ``llm_secret.json["api_key"]`` so saved credentials never leak to another
    host, port, or scheme when ``base_url`` is changed or overridden.
    """
    base = Path(config_dir or os.environ.get("WCTX_HOME") or (Path.home() / ".wiki-context")).expanduser().resolve()
    console_p = base / "console.json"
    secret_p = base / "llm_secret.json"

    cfg: dict[str, Any] = {}
    if console_p.is_file():
        try:
            loaded = json.loads(console_p.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("llm_compiler"), dict):
                cfg = loaded["llm_compiler"]
        except (OSError, ValueError):
            cfg = {}

    saved_key = ""
    saved_key_url = ""
    if secret_p.is_file():
        try:
            sec = json.loads(secret_p.read_text(encoding="utf-8"))
            if isinstance(sec, dict):
                saved_key = str(sec.get("api_key") or "").strip()
                saved_key_url = str(sec.get("api_key_base_url") or sec.get("base_url") or "").strip()
        except (OSError, ValueError):
            saved_key = ""
            saved_key_url = ""

    preset_map = {p["id"]: p for p in LLM_PROVIDER_PRESETS}
    provider = str(cfg.get("provider") or "deepseek").strip().lower()
    if provider not in preset_map:
        provider = "custom"
    preset = preset_map[provider]
    protocol = str(cfg.get("protocol") or preset["protocol"] or "openai").strip().lower()
    cfg_base_url = str(cfg.get("base_url") or preset["base_url"] or "https://api.deepseek.com/v1").strip().rstrip("/")
    eff_base_url = str(base_url).strip().rstrip("/") if (base_url and str(base_url).strip()) else cfg_base_url
    model = str(cfg.get("model") or preset["model"] or "deepseek-chat").strip()

    expected_origin = url_origin(saved_key_url) if saved_key_url else url_origin(cfg_base_url)
    target_origin = url_origin(eff_base_url)
    same_origin = bool(expected_origin is not None and target_origin is not None and expected_origin == target_origin)
    eff_saved_key = saved_key if same_origin else ""

    env_key = resolve_llm_api_key(eff_base_url, protocol=protocol)
    api_key = eff_saved_key or env_key
    key_optional = (provider == "local") or is_local_llm_url(eff_base_url)

    return {
        "provider": provider,
        "protocol": protocol,
        "base_url": eff_base_url,
        "model": model,
        "api_key": api_key,
        "api_key_origin_mismatch": bool(saved_key and not same_origin),
        "disable_thinking": bool(cfg.get("disable_thinking", provider == "local")),
        "max_tokens": max(512, min(8192, int(cfg.get("max_tokens") or 4096))),
        "ready": bool(eff_base_url and model and (api_key or key_optional)),
    }


def _extract_json_object(raw: str) -> dict[str, Any]:
    txt = (raw or "").strip()
    m = _JSON_BLOCK_RE.search(txt)
    if m:
        txt = m.group(1).strip()
    start = txt.find("{")
    end = txt.rfind("}")
    if start != -1 and end > start:
        txt = txt[start:end + 1]
    loaded = json.loads(txt)
    if not isinstance(loaded, dict):
        raise ValueError("Dream LLM output must be a JSON object")
    return loaded


def _build_dream_prompts(
    bucket_label: str,
    notes: list[MemoryNote],
    *,
    scrub_fn: Callable[[str], str] | None = None,
) -> tuple[str, str]:
    scrubber = scrub_fn or scrub_secrets
    sys_prompt = (
        "You are a precision Agent Memory Consolidation Engine (AutoDream).\n"
        "Your job is to review a bucket of active memories and return a STRICT JSON object with 3 keys:\n"
        '1. "enrich": list of {"id": "<existing_id>", "add_triggers": ["..."], "add_entities": ["..."], "add_tags": ["..."]}\n'
        "   - For notes missing or weak on `triggers`, brainstorm 3-6 colloquial aliases, synonyms, and scenario phrases\n"
        "     ('举一反三') in the same language(s) as the note so lexical search recalls it easily without embeddings.\n"
        '2. "merge": list of {"source_ids": ["id1", "id2"], "merged_text": "...", "kind": "...", "triggers": [...], "entities": [...], "tags": [...], "why": "...", "pinned": true|false}\n'
        "   - ONLY merge notes that are genuinely redundant duplicates, fragments of the same rule/fact, or related old episodes\n"
        "     that distill cleanly into one high-density procedure/fact. Never invent facts or mix unrelated topics.\n"
        '3. "conflicts": list of {"ids": ["id1", "id2"], "summary": "...", "suggested_keep_id": "<id>"}\n'
        "   - Report any mutually contradictory memories.\n\n"
        "STRICT RULES:\n"
        "- Only reference exact `id` values present in the input list.\n"
        "- Do NOT output an `id` in both `enrich` and `merge`.\n"
        "- Source-language preservation: write `merge.merged_text`, `merge.why`, and `enrich` items in the dominant\n"
        "  language of their source notes (ZH stays ZH, EN stays EN). Keep proper nouns, paths, and code identifiers\n"
        "  verbatim; never silently translate Chinese memories into English or vice versa.\n"
        "- Output valid JSON ONLY, no prose outside JSON."
    )

    items = [
        {
            "id": n.note_id,
            "kind": n.kind,
            "pinned": n.pinned,
            "trust_tier": n.trust_tier,
            "created_at": to_shanghai_iso(n.created_at),
            "updated_at": to_shanghai_iso(n.updated_at or n.created_at),
            "text": scrubber(n.text),
            "why": scrubber(n.why),
            "triggers": [scrubber(t) for t in n.triggers],
            "entities": [scrubber(e) for e in n.entities],
            "tags": [scrubber(t) for t in n.tags],
        }
        for n in notes
    ]
    usr_prompt = (
        f"Bucket: {bucket_label}\n"
        f"Active memories ({len(items)}):\n"
        + json.dumps(items, ensure_ascii=False, indent=2)
    )
    return sys_prompt, usr_prompt


def dream_memory(
    engine: MemoryEngine,
    *,
    llm_fn: LLMCallable | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    protocol: str = "openai",
    disable_thinking: bool = False,
    max_tokens: int = 4096,
    config_dir: Path | str | None = None,
    scope: str | None = None,
    project: str | None = None,
    dry_run: bool = False,
    max_notes: int = 80,
    update_portrait: bool = False,
    vault_id: str = "",
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run sleep-time consolidation over a `MemoryEngine` (global or vault store)."""
    eff_cfg_dir = _infer_privacy_config_dir(engine, config_dir)
    rt_cached: dict[str, Any] | None = None
    if engine.flat_layout and engine.cfg is not None:
        if llm_fn is None:
            rt_cached = resolve_console_llm_params(config_dir=eff_cfg_dir, base_url=base_url)
            eff_check_url = base_url or rt_cached["base_url"]
        else:
            eff_check_url = base_url or ""
        assert_vault_llm_allowed(
            engine.cfg,
            eff_check_url,
            vault_id=vault_id,
            config_dir=eff_cfg_dir,
        )

    if not engine.flat_layout:
        if load_privacy_policy(config_dir=eff_cfg_dir, memory_root=engine.root_dir).get("incognito_active"):
            return {
                "skipped": True,
                "reason": "incognito mode active",
                "dry_run": dry_run,
                "processed_notes": 0,
                "buckets": 0,
                "enriched": [],
                "merged": [],
                "superseded_ids": [],
                "conflicts": [],
                "skipped_inactive_projects": [],
                "skipped_private_projects": [],
                "errors": [],
                "noop": True,
            }

    proj_filter = None
    if project:
        pk, _, _ = resolve_project_key(project)
        proj_filter = pk or project

    if not engine.flat_layout and proj_filter:
        if is_project_private(proj_filter, config_dir=eff_cfg_dir, project_path=project or ""):
            return {
                "skipped": True,
                "reason": "project marked private in console.json",
                "dry_run": dry_run,
                "processed_notes": 0,
                "buckets": 0,
                "enriched": [],
                "merged": [],
                "superseded_ids": [],
                "conflicts": [],
                "skipped_inactive_projects": [],
                "skipped_private_projects": [proj_filter],
                "errors": [],
                "noop": True,
            }

    lint_report = engine.lint_memory(apply_expire=not dry_run)

    active = engine.list_notes(
        status="active",
        scope=scope if (scope and scope != "all") else None,
        project=proj_filter,
    )
    skipped_private_set: set[str] = set()
    if engine.flat_layout:
        # Never mutate source-anchored errata pins during automated memory consolidation
        eligible = [n for n in active if n.kind != "errata"]
        skipped_inactive_projects: list[str] = []
    elif not proj_filter:
        inactive_map = {
            str(p.get("project") or ""): str(p.get("status") or "active")
            for p in engine.list_projects()
            if p.get("status") in {"dormant", "archived"}
        }
        skipped_set: set[str] = set()
        eligible = []
        for n in active:
            if n.scope == "project" and n.project:
                proj_path = str((n.extra_fm or {}).get("project_path") or "")
                if is_project_private(n.project, config_dir=eff_cfg_dir, project_path=proj_path):
                    skipped_private_set.add(n.project)
                    continue
                if n.project in inactive_map:
                    skipped_set.add(n.project)
                    continue
            eligible.append(n)
        skipped_inactive_projects = sorted(skipped_set)
    else:
        eligible = []
        for n in active:
            if n.scope == "project" and n.project:
                proj_path = str((n.extra_fm or {}).get("project_path") or "")
                if is_project_private(n.project, config_dir=eff_cfg_dir, project_path=proj_path):
                    skipped_private_set.add(n.project)
                    continue
            eligible.append(n)
        skipped_inactive_projects = []
    skipped_private_projects = sorted(skipped_private_set)

    eligible = eligible[: max(1, int(max_notes or 80))]
    if not eligible:
        return {
            "dry_run": dry_run,
            "processed_notes": 0,
            "buckets": 0,
            "enriched": [],
            "merged": [],
            "superseded_ids": [],
            "conflicts": [],
            "skipped_inactive_projects": skipped_inactive_projects,
            "skipped_private_projects": skipped_private_projects,
            "lint": lint_report,
            "noop": True,
        }

    caller = llm_fn
    if caller is None:
        rt = rt_cached or resolve_console_llm_params(config_dir=eff_cfg_dir, base_url=base_url)
        eff_proto = protocol or rt["protocol"]
        eff_base = base_url or rt["base_url"]
        eff_key = api_key if api_key is not None else rt["api_key"]
        eff_model = model or rt["model"]
        eff_think = disable_thinking or bool(rt.get("disable_thinking"))
        caller = build_http_llm_caller(
            model=eff_model,
            base_url=eff_base,
            api_key=eff_key,
            protocol=eff_proto,
            max_tokens=max_tokens or rt["max_tokens"],
            disable_thinking=eff_think,
        )

    buckets: dict[tuple[str, str], list[MemoryNote]] = {}
    for n in eligible:
        buckets.setdefault((n.scope, n.project), []).append(n)

    enriched_out: list[dict[str, Any]] = []
    merged_out: list[dict[str, Any]] = []
    superseded_ids: list[str] = []
    conflicts_out: list[dict[str, Any]] = []
    errors: list[str] = []

    total_b = len(buckets)
    for idx, ((b_scope, b_proj), b_notes) in enumerate(sorted(buckets.items()), start=1):
        b_label = f"{b_scope}:{b_proj}" if b_proj else b_scope
        if on_progress:
            on_progress({"stage": "dreaming", "bucket": b_label, "done": idx - 1, "total": total_b})

        fresh_notes: list[MemoryNote] = []
        expected_file_hashes: dict[str, str] = {}
        for cand_n in b_notes:
            try:
                fhash = note_file_sha256(cand_n.file_path)
            except OSError:
                continue
            parsed_n = engine._parse_markdown_note(cand_n.file_path)
            if parsed_n is None:
                continue
            if parsed_n.note_id != cand_n.note_id:
                parsed_n = replace(
                    parsed_n,
                    note_id=cand_n.note_id,
                    access_count=cand_n.access_count,
                    last_accessed_at=cand_n.last_accessed_at,
                )
            if parsed_n.status != "active":
                continue
            fresh_notes.append(parsed_n)
            expected_file_hashes[cand_n.note_id] = fhash
        if not fresh_notes:
            continue

        by_id = {n.note_id: n for n in fresh_notes}
        sys_p, usr_p = _build_dream_prompts(b_label, fresh_notes, scrub_fn=engine._scrub)
        try:
            raw_resp = caller(sys_p, usr_p)
            plan_obj = _extract_json_object(raw_resp)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{b_label}: {exc}")
            continue

        merged_source_ids: set[str] = set()

        # 1) Apply/preview merges first so merged sources aren't doubly enriched
        raw_merges = plan_obj.get("merge") if isinstance(plan_obj.get("merge"), list) else []
        for m in raw_merges:
            if not isinstance(m, dict):
                continue
            src_ids = [
                str(x).strip()
                for x in (m.get("source_ids") or ())
                if str(x).strip() in by_id and str(x).strip() not in merged_source_ids
            ]
            if len(src_ids) < 2:
                continue
            merged_text = engine._scrub(str(m.get("merged_text") or "").strip())
            if not merged_text:
                continue

            src_notes = [by_id[sid] for sid in src_ids]
            min_tier = min(sn.trust_tier for sn in src_notes)
            max_tier = max(sn.trust_tier for sn in src_notes)
            if min_tier != max_tier:
                continue

            cand_kind = str(m.get("kind") or src_notes[0].kind).strip().lower()
            if cand_kind not in VALID_MEMORY_KINDS or cand_kind == "errata":
                cand_kind = src_notes[0].kind

            all_trigs = _clean_str_list(
                [*(m.get("triggers") or ()), *(t for sn in src_notes for t in sn.triggers)],
                limit=20,
            )
            all_ents = _clean_str_list(
                [*(m.get("entities") or ()), *(e for sn in src_notes for e in sn.entities)],
                limit=16,
            )
            all_tags = _clean_str_list(
                [*(m.get("tags") or ()), *(tg for sn in src_notes for tg in sn.tags)],
                limit=16,
                tag_mode=True,
            )
            all_srcs = list(dict.fromkeys(rs for sn in src_notes for rs in sn.related_sources))
            m_why = engine._scrub(str(m.get("why") or "dream-consolidated").strip())
            raw_m_pinned = bool(m.get("pinned")) if isinstance(m.get("pinned"), bool) else any(sn.pinned for sn in src_notes)
            m_pinned = raw_m_pinned if min_tier >= TRUST_TIER_CONFIRMED else False

            if dry_run:
                merged_source_ids.update(src_ids)
                merged_out.append({
                    "bucket": b_label,
                    "source_ids": src_ids,
                    "merged_text": merged_text,
                    "kind": cand_kind,
                    "triggers": all_trigs,
                    "dry_run": True,
                })
                superseded_ids.extend(src_ids)
                continue

            try:
                new_note, merged_sids = engine.merge_notes(
                    source_ids=src_ids,
                    merged_text=merged_text,
                    kind=cand_kind,
                    scope=b_scope,
                    project=b_proj,
                    related_sources=all_srcs,
                    tags=all_tags,
                    triggers=all_trigs,
                    entities=all_ents,
                    why=m_why,
                    author="dream",
                    pinned=m_pinned,
                    trust_tier=min_tier,
                    expected_file_hashes={
                        sid: expected_file_hashes[sid]
                        for sid in src_ids
                        if sid in expected_file_hashes
                    },
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{b_label} merge {src_ids}: {exc}")
                continue

            merged_source_ids.update(merged_sids)
            superseded_ids.extend(merged_sids)
            merged_out.append({
                "bucket": b_label,
                "new_id": new_note.note_id,
                "source_ids": list(merged_sids),
                "merged_text": new_note.text,
                "kind": new_note.kind,
                "triggers": list(new_note.triggers),
            })

        # 2) Apply/preview trigger & entity enrichments
        raw_enriches = plan_obj.get("enrich") if isinstance(plan_obj.get("enrich"), list) else []
        for e in raw_enriches:
            if not isinstance(e, dict):
                continue
            nid = str(e.get("id") or "").strip()
            if nid not in by_id or nid in merged_source_ids:
                continue
            cur = by_id[nid]
            add_trigs = _clean_str_list([engine._scrub(str(x)) for x in (e.get("add_triggers") or ())], limit=20)
            add_ents = _clean_str_list([engine._scrub(str(x)) for x in (e.get("add_entities") or ())], limit=16)
            add_tags = _clean_str_list([engine._scrub(str(x)) for x in (e.get("add_tags") or ())], limit=16, tag_mode=True)

            new_trigs = _clean_str_list([*cur.triggers, *add_trigs], limit=20)
            new_ents = _clean_str_list([*cur.entities, *add_ents], limit=16)
            new_tags = _clean_str_list([*cur.tags, *add_tags], limit=16, tag_mode=True)
            if (
                tuple(new_trigs) == cur.triggers
                and tuple(new_ents) == cur.entities
                and tuple(new_tags) == cur.tags
            ):
                continue

            if not dry_run:
                try:
                    upd_res = engine.update_note(
                        nid,
                        triggers=new_trigs,
                        entities=new_ents,
                        tags=new_tags,
                        expected_file_hash=expected_file_hashes.get(nid),
                    )
                    if upd_res is None:
                        continue
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{b_label} enrich {nid}: {exc}")
                    continue
            enriched_out.append({
                "id": nid,
                "bucket": b_label,
                "added_triggers": [t for t in new_trigs if t not in cur.triggers],
                "added_entities": [en for en in new_ents if en not in cur.entities],
                "added_tags": [tg for tg in new_tags if tg not in cur.tags],
            })

        # 3) Collect conflict reports
        raw_conflicts = plan_obj.get("conflicts") if isinstance(plan_obj.get("conflicts"), list) else []
        for c in raw_conflicts:
            if not isinstance(c, dict):
                continue
            c_ids = [str(x).strip() for x in (c.get("ids") or ()) if str(x).strip() in by_id]
            if len(c_ids) < 2:
                continue
            sugg = str(c.get("suggested_keep_id") or "").strip()
            conflicts_out.append({
                "bucket": b_label,
                "ids": c_ids,
                "summary": str(c.get("summary") or "").strip(),
                "suggested_keep_id": sugg if sugg in by_id else "",
            })

    if not dry_run and not engine.flat_layout:
        engine.rebuild_index()

    portrait_rep: dict[str, Any] | None = None
    if update_portrait and not engine.flat_layout:
        portrait_rep = generate_portrait(
            engine,
            llm_fn=llm_fn,
            model=model,
            base_url=base_url,
            api_key=api_key,
            protocol=protocol,
            disable_thinking=disable_thinking,
            max_tokens=min(2048, max_tokens),
            config_dir=eff_cfg_dir,
            dry_run=dry_run,
        )

    out: dict[str, Any] = {
        "dry_run": dry_run,
        "processed_notes": len(eligible),
        "buckets": total_b,
        "enriched": enriched_out,
        "merged": merged_out,
        "superseded_ids": superseded_ids,
        "conflicts": conflicts_out,
        "skipped_inactive_projects": skipped_inactive_projects,
        "skipped_private_projects": skipped_private_projects,
        "errors": errors,
        "lint": lint_report,
        "core_path": str(engine._core_path) if not engine.flat_layout else "",
    }
    if portrait_rep is not None:
        out["portrait"] = portrait_rep
    return out


_PORTRAIT_SECTIONS: tuple[tuple[str, str], ...] = (
    ("Boundaries & Rules", "boundaries"),
    ("Preferences", "preferences"),
    ("Working Style & Context", "working_style"),
)
_PORTRAIT_SECTION_KEYS = frozenset(k for _t, k in _PORTRAIT_SECTIONS)
_PORTRAIT_EID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_PORTRAIT_BULLET_META_RE = re.compile(
    r"<!--\s*blk:(b-[A-Za-z0-9_-]+)(?:\s+eids=([A-Za-z0-9_,\s-]*))?\s*-->"
)
_PORTRAIT_SUMMARY_EIDS_RE = re.compile(r"<!--\s*summary_eids=([A-Za-z0-9_,\s-]*)\s*-->")
_PORTRAIT_EMPTY_SUMMARY = "(No confirmed memories yet.)"
_PORTRAIT_MAX_PER_SECTION = 8
_PORTRAIT_MAX_EIDS_PER_BULLET = 6
_PORTRAIT_BATCH_SIZE = 24
_PORTRAIT_SEED_MAX_OPS = 24
_PORTRAIT_INC_MAX_OPS = 6


def _portrait_env_enabled(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    s = str(raw).strip().lower()
    if s in {"1", "true", "yes", "on"}:
        return True
    if s in {"0", "false", "no", "off"}:
        return False
    return default


def _sanitize_portrait_text(text: str) -> str:
    """Iteratively remove HTML comment markers to a fixed point before slicing."""
    s = str(text or "")
    while "<!--" in s or "-->" in s:
        nxt = s.replace("<!--", " ").replace("-->", " ")
        if nxt == s:
            break
        s = nxt
    return re.sub(r"\s+", " ", s).strip()


def _cap_portrait_summary(summary: str, max_chars: int = 350) -> str:
    cap = min(max(0, int(max_chars)), 350)
    if cap <= 0:
        return ""
    s = _sanitize_portrait_text(summary)
    if len(s) <= cap:
        return s
    return s[: max(1, cap - 1)].rstrip() + "…"


def _sha256_file_or_missing(path: Path) -> str:
    if not path.is_file():
        return "<MISSING>"
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "<ERROR>"


def _stable_block_id(section: str, seed: str) -> str:
    return "b-" + hashlib.sha256(f"{section}:{seed}".encode("utf-8")).hexdigest()[:8]


def _clean_portrait_eids(raw: Any, *, valid_ids: set[str] | None = None, limit: int = 24) -> list[str]:
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",")]
    elif isinstance(raw, (list, tuple)):
        parts = [str(p).strip() for p in raw]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        if not p or p in seen or not _PORTRAIT_EID_RE.match(p):
            continue
        if valid_ids is not None and p not in valid_ids:
            continue
        seen.add(p)
        out.append(p)
        if limit and len(out) >= limit:
            break
    return out


def read_portrait_summary(memory_root: Path | str, *, max_chars: int = 350) -> str:
    """Read only the `## Compact Summary` block from standalone `PORTRAIT.md` (<=350 chars)."""
    cap = min(max(0, int(max_chars)), 350)
    if cap <= 0:
        return ""
    portrait_p = Path(memory_root).expanduser().resolve() / "PORTRAIT.md"
    if not portrait_p.is_file():
        return ""
    try:
        raw = portrait_p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    # Strip complete HTML comments BEFORE splitting on `## ` headings
    cleaned_raw = re.sub(r"<!--.*?-->", "", raw, flags=re.DOTALL)
    in_summary = False
    buf: list[str] = []
    for ln in cleaned_raw.splitlines():
        s = ln.strip()
        if s.startswith("## "):
            if s.lower() == "## compact summary":
                in_summary = True
                continue
            if in_summary:
                break
        elif in_summary:
            if s and not s.startswith(">"):
                buf.append(s)
    joined = " ".join(buf)
    # Defense-in-depth against stray unclosed comment opener
    if "<!--" in joined:
        joined = joined.split("<!--", 1)[0]
    joined = _sanitize_portrait_text(joined)
    if not joined or joined == _PORTRAIT_EMPTY_SUMMARY:
        return ""
    return _cap_portrait_summary(scrub_secrets(joined), max_chars=cap)


def _parse_portrait_markdown(raw: str) -> dict[str, Any]:
    """Parse existing PORTRAIT.md inline Store of Record (bullets + blk IDs + summary_eids)."""
    has_markers = bool(_PORTRAIT_SUMMARY_EIDS_RE.search(raw) or _PORTRAIT_BULLET_META_RE.search(raw))
    last_updated = ""
    m_lu = re.search(r">\s*Last updated:\s*([^|\n]+)", raw)
    if m_lu:
        last_updated = m_lu.group(1).strip()

    title_to_key = {title.lower(): key for title, key in _PORTRAIT_SECTIONS}
    blocks: dict[str, list[dict[str, Any]]] = {k: [] for _t, k in _PORTRAIT_SECTIONS}
    summary_lines: list[str] = []
    summary_eids: list[str] = []
    cur_sec: str | None = None
    in_summary = False

    for raw_ln in raw.splitlines():
        s = raw_ln.strip()
        if s.startswith("## "):
            heading = s[3:].strip().lower()
            in_summary = heading == "compact summary"
            cur_sec = title_to_key.get(heading)
            continue
        if in_summary:
            sm = _PORTRAIT_SUMMARY_EIDS_RE.search(s)
            if sm:
                summary_eids = _clean_portrait_eids(sm.group(1), limit=24)
                s = _PORTRAIT_SUMMARY_EIDS_RE.sub("", s).strip()
            if s and not s.startswith(">"):
                summary_lines.append(s)
            continue
        if cur_sec and s.startswith("- "):
            line_body = s[2:].strip()
            bm = _PORTRAIT_BULLET_META_RE.search(line_body)
            blk_id = ""
            eids: list[str] = []
            if bm:
                blk_id = bm.group(1)
                eids = _clean_portrait_eids(bm.group(2) or "", limit=_PORTRAIT_MAX_EIDS_PER_BULLET)
                line_body = _PORTRAIT_BULLET_META_RE.sub("", line_body).strip()
            txt = _sanitize_portrait_text(line_body)[:160]
            if txt:
                blocks[cur_sec].append({
                    "id": blk_id or _stable_block_id(cur_sec, ",".join(eids) or txt),
                    "text": txt,
                    "eids": eids,
                })

    summary_txt = " ".join(summary_lines)
    if "<!--" in summary_txt:
        summary_txt = summary_txt.split("<!--", 1)[0]
    summary_txt = _sanitize_portrait_text(summary_txt)
    if summary_txt == _PORTRAIT_EMPTY_SUMMARY:
        summary_txt = ""
    return {
        "has_markers": has_markers,
        "last_updated": last_updated,
        "summary": summary_txt,
        "summary_eids": summary_eids,
        "blocks": blocks,
    }


def _portrait_block_union_eids(blocks: dict[str, list[dict[str, Any]]], summary_eids: list[str]) -> list[str]:
    seen: set[str] = set()
    for sec in _PORTRAIT_SECTION_KEYS:
        for blk in blocks.get(sec, ()):
            for eid in blk.get("eids", ()):
                if eid:
                    seen.add(eid)
    for eid in summary_eids:
        if eid:
            seen.add(eid)
    return sorted(seen)


def _deterministic_portrait_data(confirmed_notes: list[MemoryNote], scrubber: Callable[[str], str]) -> dict[str, Any]:
    blocks: dict[str, list[dict[str, Any]]] = {k: [] for _t, k in _PORTRAIT_SECTIONS}
    summary_parts: list[str] = []
    summary_eids: list[str] = []
    for n in confirmed_notes[:18]:
        snippet = _sanitize_portrait_text(scrubber(n.text))[:140]
        if not snippet:
            continue
        if n.kind == "rule":
            sec = "boundaries"
        elif n.kind == "preference":
            sec = "preferences"
        else:
            sec = "working_style"
        if len(blocks[sec]) < 5:
            blocks[sec].append({
                "id": _stable_block_id(sec, n.note_id),
                "text": snippet,
                "eids": [n.note_id],
            })
    for sec in ("boundaries", "preferences", "working_style"):
        for blk in blocks[sec][:2]:
            summary_parts.append(blk["text"])
            for eid in blk["eids"]:
                if eid not in summary_eids:
                    summary_eids.append(eid)
    summary = _cap_portrait_summary("; ".join(summary_parts), max_chars=350)
    return {
        "summary": summary,
        "summary_eids": summary_eids[:24],
        "blocks": blocks,
        "evidence_ids": _portrait_block_union_eids(blocks, summary_eids[:24]),
    }


def _render_portrait_markdown(data: dict[str, Any], now_iso: str) -> str:
    raw_summary = _sanitize_portrait_text(str(data.get("summary") or ""))
    summary = _cap_portrait_summary(raw_summary, max_chars=350)
    summary_eids = _clean_portrait_eids(data.get("summary_eids") or (), limit=24)
    blocks: dict[str, list[dict[str, Any]]] = data.get("blocks") or {}
    if not blocks:
        blocks = {k: [] for _t, k in _PORTRAIT_SECTIONS}
        for _t, key in _PORTRAIT_SECTIONS:
            for it in (data.get(key) or ())[:_PORTRAIT_MAX_PER_SECTION]:
                txt = _sanitize_portrait_text(str(it))[:160]
                if txt:
                    blocks[key].append({"id": _stable_block_id(key, txt), "text": txt, "eids": []})

    lines = [
        "# User Portrait (`PORTRAIT.md`)",
        "",
        "> Auto-generated standalone read-only user portrait from confirmed (`trust_tier>=2`) memories.",
        f"> Last updated: {now_iso} | Isolated from `CORE.md` & `memory.sqlite`; set `WCTX_PROFILE_INJECT=0` to disable injection.",
        "",
        "## Compact Summary",
        summary or _PORTRAIT_EMPTY_SUMMARY,
        f"<!-- summary_eids={','.join(summary_eids)} -->",
        "",
    ]
    for title, key in _PORTRAIT_SECTIONS:
        items = blocks.get(key) or []
        if items:
            lines.append(f"## {title}")
            for blk in items[:_PORTRAIT_MAX_PER_SECTION]:
                txt = _sanitize_portrait_text(str(blk.get("text") or ""))[:160]
                if not txt:
                    continue
                bid = str(blk.get("id") or _stable_block_id(key, txt))
                eids = _clean_portrait_eids(blk.get("eids") or (), limit=_PORTRAIT_MAX_EIDS_PER_BULLET)
                lines.append(f"- {txt} <!-- blk:{bid} eids={','.join(eids)} -->")
            lines.append("")
    all_eids = _portrait_block_union_eids(blocks, summary_eids)
    if all_eids:
        lines.append("## Evidence IDs")
        lines.append(", ".join(f"`{eid}`" for eid in all_eids[:48]))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _load_portrait_state(state_path: Path) -> tuple[dict[str, str], str]:
    if not state_path.is_file():
        return {}, "<MISSING>"
    try:
        raw_bytes = state_path.read_bytes()
        sha = hashlib.sha256(raw_bytes).hexdigest()
        loaded = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        if isinstance(loaded, dict) and isinstance(loaded.get("manifest"), dict):
            return {
                str(k): str(v)
                for k, v in loaded["manifest"].items()
                if str(k).strip() and str(v).strip()
            }, sha
        return {}, sha
    except (OSError, ValueError):
        return {}, _sha256_file_or_missing(state_path)


def _derive_summary_from_blocks(blocks: dict[str, list[dict[str, Any]]]) -> tuple[str, list[str]]:
    parts: list[str] = []
    eids: list[str] = []
    for sec in ("boundaries", "preferences", "working_style"):
        for blk in (blocks.get(sec) or ())[:2]:
            txt = _sanitize_portrait_text(str(blk.get("text") or ""))
            if txt:
                parts.append(txt)
                for eid in blk.get("eids") or ():
                    if eid not in eids:
                        eids.append(eid)
    return _cap_portrait_summary("; ".join(parts), max_chars=350), eids[:24]


def _generate_portrait_legacy(
    engine: MemoryEngine,
    *,
    confirmed: list[MemoryNote],
    llm_fn: LLMCallable | None,
    model: str | None,
    base_url: str | None,
    api_key: str | None,
    protocol: str,
    disable_thinking: bool,
    max_tokens: int,
    config_dir: Path | str | None,
    dry_run: bool,
    use_llm: bool,
) -> dict[str, Any]:
    now_iso = _iso_utc(_utc_now())
    scrubber = engine._scrub
    valid_ids = {n.note_id for n in confirmed}
    caller: LLMCallable | None = llm_fn
    if caller is None and use_llm:
        rt = resolve_console_llm_params(config_dir=config_dir, base_url=base_url)
        if model or base_url or api_key is not None or rt.get("ready"):
            caller = _resolve_autofill_caller(
                llm_fn=None,
                model=model,
                base_url=base_url,
                api_key=api_key,
                protocol=protocol,
                disable_thinking=disable_thinking,
                max_tokens=max_tokens,
                config_dir=config_dir,
            )
    portrait_data: dict[str, Any] | None = None
    if caller is not None:
        sys_p = (
            "You synthesize an actionable, standalone User Portrait from confirmed engineering memories.\n"
            "Do NOT output personality test labels (no MBTI / Big Five scores). Cite ONLY exact input `id` values.\n"
            'Return STRICT JSON: {"summary": "<=350 chars concise summary>", "boundaries": [...], '
            '"preferences": [...], "working_style": [...], "evidence_ids": [...]}.'
        )
        items = [
            {"id": n.note_id, "kind": n.kind, "scope": n.scope, "text": scrubber(n.text), "why": scrubber(n.why)}
            for n in confirmed[:40]
        ]
        try:
            parsed = _extract_json_object(caller(sys_p, "Confirmed memories:\n" + json.dumps(items, ensure_ascii=False, indent=2)))
            raw_eids = [str(x).strip() for x in (parsed.get("evidence_ids") or ()) if str(x).strip() in valid_ids]
            portrait_data = {
                "summary": _cap_portrait_summary(scrubber(str(parsed.get("summary") or "")), max_chars=350),
                "summary_eids": raw_eids[:24],
                "boundaries": [_sanitize_portrait_text(scrubber(str(x)))[:160] for x in (parsed.get("boundaries") or ()) if str(x).strip()][:8],
                "preferences": [_sanitize_portrait_text(scrubber(str(x)))[:160] for x in (parsed.get("preferences") or ()) if str(x).strip()][:8],
                "working_style": [_sanitize_portrait_text(scrubber(str(x)))[:160] for x in (parsed.get("working_style") or ()) if str(x).strip()][:8],
                "evidence_ids": raw_eids,
            }
        except Exception:  # noqa: BLE001
            portrait_data = None
    if portrait_data is None or not portrait_data.get("summary"):
        portrait_data = _deterministic_portrait_data(confirmed, scrubber)
    md_text = _render_portrait_markdown(portrait_data, now_iso)
    portrait_path = engine.root_dir / "PORTRAIT.md"
    if not dry_run:
        engine.root_dir.mkdir(parents=True, exist_ok=True)
        with file_lock(engine._lock_path, blocking=True):
            atomic_write_text(portrait_path, md_text)
    return {
        "dry_run": dry_run,
        "portrait_path": str(portrait_path),
        "summary": portrait_data["summary"],
        "summary_chars": len(portrait_data["summary"]),
        "confirmed_count": len(confirmed),
        "evidence_ids": portrait_data["evidence_ids"],
    }


def generate_portrait(
    engine: MemoryEngine,
    *,
    llm_fn: LLMCallable | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    protocol: str = "openai",
    disable_thinking: bool = False,
    max_tokens: int = 1024,
    config_dir: Path | str | None = None,
    dry_run: bool = False,
    use_llm: bool = True,
    force: bool = False,
) -> dict[str, Any]:
    """Incrementally maintain standalone read-only `PORTRAIT.md` via block-ID delta-ops and CAS."""
    if engine.flat_layout:
        return {"skipped": True, "reason": "portrait only supported for global memory"}

    eff_cfg_dir = _infer_privacy_config_dir(engine, config_dir)
    if load_privacy_policy(config_dir=eff_cfg_dir, memory_root=engine.root_dir).get("incognito_active"):
        return {
            "skipped": True,
            "reason": "incognito mode active",
            "portrait_path": str(engine.root_dir / "PORTRAIT.md"),
            "wrote_portrait": False,
            "wrote_state": False,
        }

    now = _utc_now()
    now_iso = _iso_utc(now)
    scrubber = engine._scrub
    skipped_private_set: set[str] = set()
    confirmed: list[MemoryNote] = []
    for n in engine.list_notes(status="active"):
        if n.trust_tier < TRUST_TIER_CONFIRMED or _is_expired(n.expires_at, now):
            continue
        if n.scope == "project" and n.project:
            proj_path = str((n.extra_fm or {}).get("project_path") or "")
            if is_project_private(n.project, config_dir=eff_cfg_dir, project_path=proj_path):
                skipped_private_set.add(n.project)
                continue
        confirmed.append(n)
    skipped_private_projects = sorted(skipped_private_set)
    # Newest-first within kind/importance priority (fixes oldest-first [:40] eviction)
    confirmed.sort(
        key=lambda n: (
            {"rule": 0, "profile": 1, "preference": 2, "episode": 3}.get(n.kind, 4),
            -n.importance,
            -parse_iso_epoch(n.updated_at or n.created_at),
            n.note_id,
        )
    )
    if not _portrait_env_enabled("WCTX_PORTRAIT_DELTA_OPS", True):
        if not confirmed:
            return {"skipped": True, "reason": "no confirmed (trust_tier>=2) memories available"}
        return _generate_portrait_legacy(
            engine,
            confirmed=confirmed,
            llm_fn=llm_fn,
            model=model,
            base_url=base_url,
            api_key=api_key,
            protocol=protocol,
            disable_thinking=disable_thinking,
            max_tokens=max_tokens,
            config_dir=config_dir,
            dry_run=dry_run,
            use_llm=use_llm,
        )

    portrait_path = engine.root_dir / "PORTRAIT.md"
    state_path = engine.root_dir / ".index" / "portrait_state.json"
    expected_portrait_sha = _sha256_file_or_missing(portrait_path)
    existing_raw = ""
    if portrait_path.is_file():
        try:
            existing_raw = portrait_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            existing_raw = ""
    manifest, expected_state_sha = _load_portrait_state(state_path)

    # Snapshot confirmed files BEFORE calling LLM (for resurrection-safe disk CAS)
    snapshot_confirmed: dict[str, tuple[Path, str]] = {}
    confirmed_sha8: dict[str, str] = {}
    confirmed_by_id: dict[str, MemoryNote] = {}
    for n in confirmed:
        try:
            fsha = note_file_sha256(n.file_path)
        except OSError:
            continue
        snapshot_confirmed[n.note_id] = (n.file_path, fsha)
        confirmed_sha8[n.note_id] = fsha[:8]
        confirmed_by_id[n.note_id] = n

    active_confirmed_ids = set(confirmed_by_id.keys())
    parsed_existing = _parse_portrait_markdown(existing_raw) if existing_raw else {
        "has_markers": False,
        "last_updated": "",
        "summary": "",
        "summary_eids": [],
        "blocks": {k: [] for _t, k in _PORTRAIT_SECTIONS},
    }

    # Always run deterministic prune first (works even with --no-llm, missing cache, or confirmed==[])
    pruned_blocks: dict[str, list[dict[str, Any]]] = {k: [] for _t, k in _PORTRAIT_SECTIONS}
    pruned_any = False
    for _t, sec in _PORTRAIT_SECTIONS:
        for blk in parsed_existing["blocks"].get(sec, ()):
            raw_eids = list(blk.get("eids") or ())
            kept_eids = [eid for eid in raw_eids if eid in active_confirmed_ids]
            if parsed_existing["has_markers"] and not kept_eids:
                pruned_any = True
                continue
            if len(kept_eids) != len(raw_eids):
                pruned_any = True
            if not parsed_existing["has_markers"] and not active_confirmed_ids:
                pruned_any = True
                continue
            pruned_blocks[sec].append({
                "id": blk["id"],
                "text": _sanitize_portrait_text(blk["text"])[:160],
                "eids": kept_eids,
            })

    raw_sum_eids = list(parsed_existing.get("summary_eids") or ())
    kept_sum_eids = [eid for eid in raw_sum_eids if eid in active_confirmed_ids]
    summary_pruned = len(kept_sum_eids) != len(raw_sum_eids)
    summary_dirty = (
        not parsed_existing["has_markers"]
        or summary_pruned
        or any(confirmed_sha8.get(eid) != manifest.get(eid) for eid in kept_sum_eids)
    )
    existing_summary = "" if summary_pruned else parsed_existing["summary"]
    if summary_pruned or existing_summary != parsed_existing["summary"]:
        pruned_any = True

    if not confirmed:
        # Empty confirmed set: prune stale portrait cleanly if needed, otherwise skip
        had_content = bool(existing_raw and (any(parsed_existing["blocks"].values()) or parsed_existing["summary"]))
        if not had_content and not portrait_path.is_file():
            return {"skipped": True, "reason": "no confirmed (trust_tier>=2) memories available"}
        empty_data = {
            "summary": "",
            "summary_eids": [],
            "blocks": {k: [] for _t, k in _PORTRAIT_SECTIONS},
            "evidence_ids": [],
        }
        md_text = _render_portrait_markdown(empty_data, now_iso)
        wrote_p = False
        wrote_s = False
        if not dry_run:
            engine.root_dir.mkdir(parents=True, exist_ok=True)
            state_path.parent.mkdir(parents=True, exist_ok=True)
            with file_lock(engine._lock_path, blocking=True):
                if _sha256_file_or_missing(portrait_path) != expected_portrait_sha or _sha256_file_or_missing(state_path) != expected_state_sha:
                    return {"cas_conflict": True, "wrote_portrait": False, "wrote_state": False, "portrait_path": str(portrait_path)}
                if md_text != existing_raw:
                    atomic_write_text(portrait_path, md_text)
                    wrote_p = True
                new_state_str = json.dumps({"manifest": {}, "last_evaluated_at": now_iso}, ensure_ascii=False, indent=2) + "\n"
                cur_state_str = state_path.read_text(encoding="utf-8", errors="replace") if state_path.is_file() else ""
                if new_state_str != cur_state_str:
                    atomic_write_text(state_path, new_state_str)
                    wrote_s = True
        return {
            "dry_run": dry_run,
            "pruned_empty": True,
            "noop": not had_content and not pruned_any,
            "byte_identical": (not wrote_p) if not dry_run else (not had_content),
            "wrote_portrait": wrote_p,
            "wrote_state": wrote_s,
            "portrait_path": str(portrait_path),
            "summary": "",
            "summary_chars": 0,
            "confirmed_count": 0,
            "evidence_ids": [],
        }

    # Determine dirty confirmed notes vs derived manifest
    removed_manifest_ids = sorted(set(manifest.keys()) - active_confirmed_ids)
    dirty_notes = [
        n for n in confirmed
        if force or (manifest.get(n.note_id) != confirmed_sha8.get(n.note_id))
    ]
    cited_ids = set(_portrait_block_union_eids(pruned_blocks, kept_sum_eids))
    dirty_notes.sort(
        key=lambda n: (
            0 if n.note_id in cited_ids else 1,
            {"rule": 0, "profile": 1, "preference": 2, "episode": 3}.get(n.kind, 4),
            -parse_iso_epoch(n.updated_at or n.created_at),
            n.note_id,
        )
    )
    batch_notes = dirty_notes[:_PORTRAIT_BATCH_SIZE]
    batch_ids = [n.note_id for n in batch_notes]

    # Fast zero-LLM noop check when nothing changed and PORTRAIT.md already exists cleanly
    if not dirty_notes and not pruned_any and not removed_manifest_ids and not force and portrait_path.is_file() and parsed_existing["has_markers"]:
        return {
            "dry_run": dry_run,
            "noop": True,
            "byte_identical": True,
            "wrote_portrait": False,
            "wrote_state": False,
            "portrait_path": str(portrait_path),
            "summary": existing_summary,
            "summary_chars": len(existing_summary),
            "confirmed_count": len(confirmed),
            "evidence_ids": _portrait_block_union_eids(pruned_blocks, kept_sum_eids),
            "deferred_ids": [],
            "unaddressed_ids": [],
        }

    is_seed_mode = (not portrait_path.is_file()) or (not any(pruned_blocks.values()) and not existing_summary)
    max_ops = _PORTRAIT_SEED_MAX_OPS if is_seed_mode else _PORTRAIT_INC_MAX_OPS

    caller: LLMCallable | None = llm_fn
    if caller is None and use_llm and batch_notes:
        rt = resolve_console_llm_params(config_dir=eff_cfg_dir, base_url=base_url)
        if model or base_url or api_key is not None or rt.get("ready"):
            caller = _resolve_autofill_caller(
                llm_fn=None,
                model=model,
                base_url=base_url,
                api_key=api_key,
                protocol=protocol,
                disable_thinking=disable_thinking,
                max_tokens=max_tokens,
                config_dir=eff_cfg_dir,
            )

    new_blocks: dict[str, list[dict[str, Any]]] = {
        sec: [dict(b, eids=list(b["eids"])) for b in pruned_blocks[sec]]
        for _t, sec in _PORTRAIT_SECTIONS
    }
    new_summary = existing_summary
    new_summary_eids = list(kept_sum_eids)
    new_manifest = {k: v for k, v in manifest.items() if k in active_confirmed_ids}
    deferred_ids: list[str] = []
    unaddressed_ids: list[str] = []
    warnings: list[str] = []
    content_changed = pruned_any
    llm_used = False

    if caller is not None and batch_notes:
        sys_p = (
            "You maintain a standalone User Portrait (`PORTRAIT.md`) using block-ID DELTA OPERATIONS.\n"
            "Do NOT output personality test labels (no MBTI / Big Five scores). Cite ONLY exact `id` values from the input.\n"
            "Return STRICT JSON with keys:\n"
            '- "ops": list of {"op": "add"|"update"|"remove", "section": "boundaries"|"preferences"|"working_style", '
            '"block_id": "<existing b-... for update/remove>", "text": "<concise <=160 chars>", "eids": ["<note_id>", ...]}\n'
            f"  (max {max_ops} mutation ops this run; <= {_PORTRAIT_MAX_PER_SECTION} bullets per section; <= {_PORTRAIT_MAX_EIDS_PER_BULLET} eids per bullet)\n"
            '- "noop_ids": list of dirty note IDs reviewed and requiring no portrait change\n'
            '- "set_summary": optional {"text": "<=350 chars concise summary>", "eids": ["<note_id>", ...]}\n'
            "STRICT: output valid JSON ONLY."
        )
        usr_payload = {
            "mode": "seed" if is_seed_mode else "delta",
            "max_ops": max_ops,
            "current_summary": {"text": new_summary, "eids": new_summary_eids},
            "current_blocks": new_blocks,
            "dirty_memories": [
                {
                    "id": n.note_id,
                    "kind": n.kind,
                    "scope": n.scope,
                    "text": scrubber(n.text),
                    "why": scrubber(n.why),
                }
                for n in batch_notes
            ],
        }
        try:
            parsed = _extract_json_object(caller(sys_p, json.dumps(usr_payload, ensure_ascii=False, indent=2)))
            llm_used = True
            raw_ops = parsed.get("ops") if isinstance(parsed.get("ops"), list) else []
            explicit_noop_ids = {
                eid for eid in _clean_portrait_eids(parsed.get("noop_ids") or (), valid_ids=set(batch_ids), limit=48)
            }
            applied_op_eids: set[str] = set()
            clipped_op_eids: set[str] = set()
            ops_applied = 0

            for op_obj in raw_ops:
                if not isinstance(op_obj, dict):
                    continue
                op_kind = str(op_obj.get("op") or "").strip().lower()
                sec = str(op_obj.get("section") or "").strip().lower()
                if sec not in _PORTRAIT_SECTION_KEYS:
                    continue
                op_eids = _clean_portrait_eids(op_obj.get("eids") or (), valid_ids=active_confirmed_ids, limit=_PORTRAIT_MAX_EIDS_PER_BULLET)
                if ops_applied >= max_ops:
                    clipped_op_eids.update(eid for eid in op_eids if eid in batch_ids)
                    continue
                if op_kind == "remove":
                    bid = str(op_obj.get("block_id") or "").strip()
                    before_len = len(new_blocks[sec])
                    new_blocks[sec] = [b for b in new_blocks[sec] if b["id"] != bid]
                    if len(new_blocks[sec]) != before_len:
                        ops_applied += 1
                        content_changed = True
                        applied_op_eids.update(eid for eid in op_eids if eid in batch_ids)
                elif op_kind == "update":
                    bid = str(op_obj.get("block_id") or "").strip()
                    txt = _sanitize_portrait_text(scrubber(str(op_obj.get("text") or "")))[:160]
                    if not txt or not op_eids:
                        continue
                    for b in new_blocks[sec]:
                        if b["id"] == bid:
                            if b["text"] != txt or b["eids"] != op_eids:
                                b["text"] = txt
                                b["eids"] = op_eids
                                content_changed = True
                            ops_applied += 1
                            applied_op_eids.update(eid for eid in op_eids if eid in batch_ids)
                            break
                elif op_kind == "add":
                    txt = _sanitize_portrait_text(scrubber(str(op_obj.get("text") or "")))[:160]
                    if not txt or not op_eids:
                        continue
                    if len(new_blocks[sec]) >= _PORTRAIT_MAX_PER_SECTION:
                        clipped_op_eids.update(eid for eid in op_eids if eid in batch_ids)
                        continue
                    bid = _stable_block_id(sec, ",".join(op_eids) + ":" + txt[:32])
                    existing_bids = {b["id"] for b in new_blocks[sec]}
                    if bid in existing_bids:
                        applied_op_eids.update(eid for eid in op_eids if eid in batch_ids)
                        continue
                    new_blocks[sec].append({"id": bid, "text": txt, "eids": op_eids})
                    ops_applied += 1
                    content_changed = True
                    applied_op_eids.update(eid for eid in op_eids if eid in batch_ids)

            raw_sum = parsed.get("set_summary")
            if isinstance(raw_sum, dict):
                s_eids = _clean_portrait_eids(raw_sum.get("eids") or (), valid_ids=active_confirmed_ids, limit=24)
                s_txt = _cap_portrait_summary(scrubber(str(raw_sum.get("text") or "")), max_chars=350)
                if s_txt and s_eids:
                    if s_txt != new_summary or s_eids != new_summary_eids:
                        new_summary = s_txt
                        new_summary_eids = s_eids
                        content_changed = True
                    applied_op_eids.update(eid for eid in s_eids if eid in batch_ids)
            elif isinstance(raw_sum, str) and raw_sum.strip():
                s_eids = _portrait_block_union_eids(new_blocks, [])[:24]
                s_txt = _cap_portrait_summary(scrubber(raw_sum), max_chars=350)
                if s_txt and s_eids:
                    if s_txt != new_summary or s_eids != new_summary_eids:
                        new_summary = s_txt
                        new_summary_eids = s_eids
                        content_changed = True

            # Advance manifest ONLY for reviewed/applied notes minus clipped overflow
            if not raw_ops and not explicit_noop_ids:
                # 0-op review without explicit noop_ids: mark batch reviewed to prevent infinite loop
                advance_ids = set(batch_ids)
            else:
                advance_ids = (applied_op_eids | explicit_noop_ids) - clipped_op_eids
                unaddressed = set(batch_ids) - (applied_op_eids | explicit_noop_ids | clipped_op_eids)
                if unaddressed:
                    unaddressed_ids = sorted(unaddressed)
                    warnings.append(f"LLM omitted {len(unaddressed_ids)} dirty note(s); kept dirty for retry")
            if clipped_op_eids:
                deferred_ids = sorted(clipped_op_eids)
            for nid in advance_ids:
                if nid in confirmed_sha8:
                    new_manifest[nid] = confirmed_sha8[nid]

            set_summary_applied = isinstance(raw_sum, dict) and bool(raw_sum.get("text")) and bool(new_summary_eids)
            if not set_summary_applied and (
                summary_pruned
                or not new_summary
                or not parsed_existing["has_markers"]
                or (ops_applied > 0 and summary_dirty)
            ):
                derived_s, derived_e = _derive_summary_from_blocks(new_blocks)
                if derived_s != new_summary or derived_e != new_summary_eids:
                    new_summary = derived_s
                    new_summary_eids = derived_e
                    content_changed = True
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"Portrait delta-ops LLM failed: {exc}")
            llm_used = False

    if not llm_used:
        if (not use_llm) or is_seed_mode:
            det = _deterministic_portrait_data(confirmed, scrubber)
            det_blocks = det["blocks"]
            if det_blocks != new_blocks or det["summary"] != new_summary or det["summary_eids"] != new_summary_eids:
                content_changed = True
            new_blocks = det_blocks
            new_summary = det["summary"]
            new_summary_eids = det["summary_eids"]
            if not use_llm:
                for nid, sha8 in confirmed_sha8.items():
                    new_manifest[nid] = sha8
        elif summary_dirty:
            derived_s, derived_e = _derive_summary_from_blocks(new_blocks)
            if derived_s != new_summary or derived_e != new_summary_eids:
                new_summary = derived_s
                new_summary_eids = derived_e
                content_changed = True

    all_evidence_ids = _portrait_block_union_eids(new_blocks, new_summary_eids)
    # Include un-advanced overflow in deferred_ids report
    for n in dirty_notes[_PORTRAIT_BATCH_SIZE:]:
        if n.note_id not in deferred_ids:
            deferred_ids.append(n.note_id)

    final_data = {
        "summary": new_summary,
        "summary_eids": new_summary_eids,
        "blocks": new_blocks,
        "evidence_ids": all_evidence_ids,
    }
    md_text = _render_portrait_markdown(final_data, now_iso)
    # Byte-identical preservation when no content changed
    if not content_changed and existing_raw and parsed_existing["has_markers"]:
        md_text = existing_raw

    wrote_portrait = False
    wrote_state = False
    if not dry_run:
        engine.root_dir.mkdir(parents=True, exist_ok=True)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(engine._lock_path, blocking=True):
            # Dual-file CAS check
            if (
                _sha256_file_or_missing(portrait_path) != expected_portrait_sha
                or _sha256_file_or_missing(state_path) != expected_state_sha
            ):
                return {
                    "cas_conflict": True,
                    "wrote_portrait": False,
                    "wrote_state": False,
                    "portrait_path": str(portrait_path),
                    "reason": "portrait or state changed concurrently",
                }
            # Resurrection-safe confirmed-note disk CAS (ZERO engine.* sync calls inside lock)
            commit_now = _utc_now()
            verify_ids = set(all_evidence_ids) | set(batch_ids)
            for vid in verify_ids:
                snap = snapshot_confirmed.get(vid)
                if snap is None:
                    continue
                vpath, vsha = snap
                if not vpath.is_file():
                    return {
                        "cas_conflict": True,
                        "wrote_portrait": False,
                        "wrote_state": False,
                        "portrait_path": str(portrait_path),
                        "reason": f"confirmed note removed concurrently: {vid}",
                    }
                try:
                    cur_sha = note_file_sha256(vpath)
                except OSError:
                    return {
                        "cas_conflict": True,
                        "wrote_portrait": False,
                        "wrote_state": False,
                        "portrait_path": str(portrait_path),
                        "reason": f"confirmed note unreadable concurrently: {vid}",
                    }
                if cur_sha != vsha:
                    return {
                        "cas_conflict": True,
                        "wrote_portrait": False,
                        "wrote_state": False,
                        "portrait_path": str(portrait_path),
                        "reason": f"confirmed note modified concurrently: {vid}",
                    }
                parsed_v = engine._parse_markdown_note(vpath)
                if (
                    parsed_v is None
                    or parsed_v.status != "active"
                    or parsed_v.trust_tier < TRUST_TIER_CONFIRMED
                    or _is_expired(parsed_v.expires_at, commit_now)
                ):
                    return {
                        "cas_conflict": True,
                        "wrote_portrait": False,
                        "wrote_state": False,
                        "portrait_path": str(portrait_path),
                        "reason": f"confirmed note retired/downgraded/expired concurrently: {vid}",
                    }

            if md_text != existing_raw:
                atomic_write_text(portrait_path, md_text)
                wrote_portrait = True
            cur_state_raw = state_path.read_text(encoding="utf-8", errors="replace") if state_path.is_file() else ""
            if new_manifest != manifest or not state_path.is_file() or force:
                new_state_raw = json.dumps(
                    {"manifest": dict(sorted(new_manifest.items())), "last_evaluated_at": now_iso},
                    ensure_ascii=False,
                    indent=2,
                ) + "\n"
                if new_state_raw != cur_state_raw:
                    atomic_write_text(state_path, new_state_raw)
                    wrote_state = True

    return {
        "dry_run": dry_run,
        "noop": (not content_changed) and (not dry_run and not wrote_portrait),
        "byte_identical": (not wrote_portrait) if not dry_run else (not content_changed and bool(existing_raw)),
        "wrote_portrait": wrote_portrait,
        "wrote_state": wrote_state,
        "portrait_path": str(portrait_path),
        "summary": new_summary,
        "summary_chars": len(new_summary),
        "confirmed_count": len(confirmed),
        "evidence_ids": all_evidence_ids,
        "deferred_ids": deferred_ids,
        "unaddressed_ids": unaddressed_ids,
        **({"skipped_private_projects": skipped_private_projects} if skipped_private_projects else {}),
        **({"warnings": warnings} if warnings else {}),
    }


def _resolve_autofill_caller(
    *,
    llm_fn: LLMCallable | None,
    model: str | None,
    base_url: str | None,
    api_key: str | None,
    protocol: str,
    disable_thinking: bool,
    max_tokens: int,
    config_dir: Path | str | None,
) -> LLMCallable:
    if llm_fn is not None:
        return llm_fn
    rt = resolve_console_llm_params(config_dir=config_dir, base_url=base_url)
    eff_proto = protocol or rt["protocol"]
    eff_base = base_url or rt["base_url"]
    eff_key = api_key if api_key is not None else rt["api_key"]
    eff_model = model or rt["model"]
    eff_think = disable_thinking or bool(rt.get("disable_thinking"))
    return build_http_llm_caller(
        model=eff_model,
        base_url=eff_base,
        api_key=eff_key,
        protocol=eff_proto,
        max_tokens=max_tokens or rt["max_tokens"],
        disable_thinking=eff_think,
    )


def _build_autofill_prompts(
    text: str,
    *,
    is_global: bool,
    scope: str = "",
    project: str = "",
    existing_kind: str = "",
) -> tuple[str, str]:
    if is_global:
        kind_guide = (
            'Allowed `kind` values (choose EXACTLY ONE):\n'
            '- "preference": user style, formatting, workflow, or personal habits (auto-pinned to Core)\n'
            '- "rule": strict constraints, prohibitions, or mandatory conventions ("never do X", "always Y", auto-pinned to Core)\n'
            '- "profile": user identity, role, background, skill level, or environment setup (auto-pinned to Core)\n'
            '- "fact": durable project, domain, or environment facts\n'
            '- "procedure": step-by-step workflows, troubleshooting recipes, or gotchas/workarounds\n'
            '- "reference": links, entrypoints, file locations, or resource pointers\n'
            '- "episode": time-bound decision context, incident recap, or milestone log'
        )
    else:
        kind_guide = (
            'Allowed `kind` values (choose EXACTLY ONE):\n'
            '- "errata": corrections or updates overriding outdated source documents\n'
            '- "insight": practical experience, tips, or operational notes\n'
            '- "decision": architectural conclusions or team decisions\n'
            '- "glossary": domain terms, abbreviations, or concept definitions\n'
            '- "procedure": step-by-step workflows, SOPs, or gotchas/workarounds'
        )

    pinned_rule = (
        '6. "pinned": boolean (`true` for `preference`/`rule`/`profile` or critical evergreen constraints, else `false`).'
        if is_global
        else '6. "pinned": false (always false for knowledge-base notes).'
    )

    sys_prompt = (
        "You are a precision Memory Metadata Assistant.\n"
        "Given a single user memory note, classify it and generate high-recall search metadata.\n"
        "Return a STRICT JSON object with EXACTLY these 6 keys:\n"
        f'1. "kind": one string from the allowed list below.\n{kind_guide}\n'
        '2. "triggers": list of 3-8 short colloquial aliases, synonyms, and trigger scenarios ("举一反三")\n'
        "   in the same language(s) as the note so keyword/BM25 search recalls it without embeddings.\n"
        '3. "why": short rationale/context ONLY if explicitly stated or clearly implied in the note text;\n'
        '   otherwise "" (empty string — NEVER invent or fabricate reasons).\n'
        '4. "tags": list of 1-4 concise lowercase tags (no leading `#`).\n'
        '5. "entities": list of 0-5 key tools, filenames, symbols, or domain concepts mentioned.\n'
        f"{pinned_rule}\n\n"
        "STRICT RULES:\n"
        "- Output valid JSON ONLY, no prose or markdown outside JSON."
    )

    meta_parts: list[str] = []
    if scope:
        meta_parts.append(f"scope={scope}")
    if project:
        meta_parts.append(f"project={project}")
    if existing_kind:
        meta_parts.append(f"hint_kind={existing_kind}")
    meta_line = f"Context: {', '.join(meta_parts)}\n" if meta_parts else ""
    usr_prompt = f"{meta_line}Memory text:\n{text}"
    return sys_prompt, usr_prompt


def draft_memory_fields(
    text: str,
    *,
    is_global: bool = True,
    scope: str = "",
    project: str = "",
    existing_kind: str = "",
    llm_fn: LLMCallable | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    protocol: str = "openai",
    disable_thinking: bool = False,
    max_tokens: int = 1024,
    config_dir: Path | str | None = None,
    scrub_fn: Callable[[str], str] | None = scrub_secrets,
) -> dict[str, Any]:
    """Infer structured metadata (kind, triggers, why, tags, entities, pinned) for a single note."""
    scrubber = scrub_fn or (lambda s: s)
    clean_text = scrubber((text or "").strip())
    if not clean_text:
        raise ValueError("Memory text must not be empty")

    if is_global and config_dir is not None:
        if load_privacy_policy(config_dir=config_dir).get("incognito_active"):
            raise PermissionError("Incognito mode is active; outbound LLM autofill is blocked.")
        if project:
            pk, _, _ = resolve_project_key(project)
            if is_project_private(pk or project, config_dir=config_dir, project_path=project):
                raise PermissionError(f"Project '{project}' is marked private in console.json.")

    allowed = GLOBAL_AUTOFILL_KINDS if is_global else VAULT_AUTOFILL_KINDS
    default_kind = "fact" if is_global else "insight"
    hint_norm = (existing_kind or "").strip().lower()
    fallback_kind = hint_norm if hint_norm in allowed else default_kind

    caller = _resolve_autofill_caller(
        llm_fn=llm_fn,
        model=model,
        base_url=base_url,
        api_key=api_key,
        protocol=protocol,
        disable_thinking=disable_thinking,
        max_tokens=max_tokens,
        config_dir=config_dir,
    )
    sys_p, usr_p = _build_autofill_prompts(
        clean_text,
        is_global=is_global,
        scope=scope,
        project=project,
        existing_kind=hint_norm if hint_norm in allowed else "",
    )
    raw_resp = caller(sys_p, usr_p)
    parsed = _extract_json_object(raw_resp)

    raw_kind = str(parsed.get("kind") or "").strip().lower()
    kind = raw_kind if raw_kind in allowed else fallback_kind

    raw_triggers = parsed.get("triggers")
    triggers = _clean_str_list(
        [scrubber(str(x)) for x in raw_triggers] if isinstance(raw_triggers, list) else (),
        limit=12,
    )
    raw_tags = parsed.get("tags")
    tags = _clean_str_list(
        [scrubber(str(x)) for x in raw_tags] if isinstance(raw_tags, list) else (),
        limit=8,
        tag_mode=True,
    )
    raw_entities = parsed.get("entities")
    entities = _clean_str_list(
        [scrubber(str(x)) for x in raw_entities] if isinstance(raw_entities, list) else (),
        limit=10,
    )
    why = scrubber(str(parsed.get("why") or "").strip())
    if is_global:
        pinned = True if kind in CORE_MEMORY_KINDS else bool(parsed.get("pinned", False))
    else:
        pinned = False

    return {
        "kind": kind,
        "triggers": triggers,
        "why": why,
        "tags": tags,
        "entities": entities,
        "pinned": pinned,
    }


def enrich_memory_note(
    engine: MemoryEngine,
    note_id: str,
    *,
    auto_kind: bool = True,
    auto_pinned: bool = True,
    overwrite_existing: bool = False,
    llm_fn: LLMCallable | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    protocol: str = "openai",
    disable_thinking: bool = False,
    max_tokens: int = 1024,
    config_dir: Path | str | None = None,
    vault_id: str = "",
) -> dict[str, Any]:
    """Enrich an existing saved memory note non-destructively using LLM metadata inference."""
    eff_cfg_dir = _infer_privacy_config_dir(engine, config_dir)
    if engine.flat_layout and engine.cfg is not None:
        if llm_fn is None:
            rt_check = resolve_console_llm_params(config_dir=eff_cfg_dir, base_url=base_url)
            eff_check_url = base_url or rt_check["base_url"]
        else:
            eff_check_url = base_url or ""
        assert_vault_llm_allowed(
            engine.cfg,
            eff_check_url,
            vault_id=vault_id,
            config_dir=eff_cfg_dir,
        )
    elif not engine.flat_layout:
        if load_privacy_policy(config_dir=eff_cfg_dir, memory_root=engine.root_dir).get("incognito_active"):
            raise PermissionError("Incognito mode is active; outbound LLM enrichment is blocked.")

    note = engine.get_note(note_id)
    if note is None or not note.file_path.is_file():
        raise KeyError(f"Memory note '{note_id}' not found")
    try:
        expected_hash = note_file_sha256(note.file_path)
    except OSError as exc:
        raise KeyError(f"Memory note '{note_id}' unreadable") from exc
    fresh_note = engine._parse_markdown_note(note.file_path) or note
    if not engine.flat_layout and fresh_note.scope == "project" and fresh_note.project:
        proj_path = str((fresh_note.extra_fm or {}).get("project_path") or "")
        if is_project_private(fresh_note.project, config_dir=eff_cfg_dir, project_path=proj_path):
            raise PermissionError(f"Project '{fresh_note.project}' is marked private in console.json.")

    draft = draft_memory_fields(
        fresh_note.text,
        is_global=not engine.flat_layout,
        scope=fresh_note.scope,
        project=fresh_note.project,
        existing_kind=fresh_note.kind,
        llm_fn=llm_fn,
        model=model,
        base_url=base_url,
        api_key=api_key,
        protocol=protocol,
        disable_thinking=disable_thinking,
        max_tokens=max_tokens,
        config_dir=eff_cfg_dir,
        scrub_fn=engine._scrub,
    )

    new_kind = draft["kind"] if auto_kind else fresh_note.kind
    new_triggers = (
        list(draft["triggers"])
        if overwrite_existing
        else _clean_str_list([*fresh_note.triggers, *draft["triggers"]], limit=20)
    )
    new_entities = (
        list(draft["entities"])
        if overwrite_existing
        else _clean_str_list([*fresh_note.entities, *draft["entities"]], limit=16)
    )
    new_tags = (
        list(draft["tags"])
        if overwrite_existing
        else _clean_str_list([*fresh_note.tags, *draft["tags"]], limit=16, tag_mode=True)
    )
    new_why = draft["why"] if (overwrite_existing or not fresh_note.why) else fresh_note.why
    if engine.flat_layout:
        new_pinned = fresh_note.pinned
    elif fresh_note.trust_tier < TRUST_TIER_CONFIRMED:
        new_pinned = False
    elif auto_pinned:
        new_pinned = True if (new_kind in CORE_MEMORY_KINDS or fresh_note.pinned or draft["pinned"]) else False
    else:
        new_pinned = fresh_note.pinned

    updated = engine.update_note(
        note_id,
        kind=new_kind,
        triggers=new_triggers,
        entities=new_entities,
        tags=new_tags,
        why=new_why,
        pinned=new_pinned,
        expected_file_hash=expected_hash,
    )
    if updated is None:
        raise KeyError(f"Memory note '{note_id}' not found")

    return {"note": updated, "draft": draft}
