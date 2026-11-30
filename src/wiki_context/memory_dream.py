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

import json
import os
import re
from pathlib import Path
from typing import Any, Callable

from .compiler import LLMCallable, LLM_PROVIDER_PRESETS, build_http_llm_caller, is_local_llm_url
from .memory import (
    VALID_MEMORY_KINDS,
    MemoryEngine,
    MemoryNote,
    _clean_str_list,
    resolve_project_key,
)
from .net import resolve_llm_api_key

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.I)


def resolve_console_llm_params(config_dir: Path | str | None = None) -> dict[str, Any]:
    """Read LLM configuration from `~/.wiki-context/console.json` + `llm_secret.json` + env."""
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
    if secret_p.is_file():
        try:
            sec = json.loads(secret_p.read_text(encoding="utf-8"))
            if isinstance(sec, dict):
                saved_key = str(sec.get("api_key") or "").strip()
        except (OSError, ValueError):
            saved_key = ""

    preset_map = {p["id"]: p for p in LLM_PROVIDER_PRESETS}
    provider = str(cfg.get("provider") or "deepseek").strip().lower()
    if provider not in preset_map:
        provider = "custom"
    preset = preset_map[provider]
    protocol = str(cfg.get("protocol") or preset["protocol"] or "openai").strip().lower()
    base_url = str(cfg.get("base_url") or preset["base_url"] or "https://api.deepseek.com/v1").strip().rstrip("/")
    model = str(cfg.get("model") or preset["model"] or "deepseek-chat").strip()
    env_key = resolve_llm_api_key(base_url, protocol=protocol)
    api_key = saved_key or env_key
    key_optional = (provider == "local") or is_local_llm_url(base_url)

    return {
        "provider": provider,
        "protocol": protocol,
        "base_url": base_url,
        "model": model,
        "api_key": api_key,
        "disable_thinking": bool(cfg.get("disable_thinking", provider == "local")),
        "max_tokens": max(512, min(8192, int(cfg.get("max_tokens") or 4096))),
        "ready": bool(base_url and model and (api_key or key_optional)),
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


def _build_dream_prompts(bucket_label: str, notes: list[MemoryNote]) -> tuple[str, str]:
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
        "- Output valid JSON ONLY, no prose outside JSON."
    )

    items = [
        {
            "id": n.note_id,
            "kind": n.kind,
            "pinned": n.pinned,
            "created_at": n.created_at,
            "updated_at": n.updated_at or n.created_at,
            "text": n.text,
            "why": n.why,
            "triggers": list(n.triggers),
            "entities": list(n.entities),
            "tags": list(n.tags),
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
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run sleep-time consolidation over a `MemoryEngine` (global or vault store)."""
    lint_report = engine.lint_memory(apply_expire=not dry_run)

    proj_filter = None
    if project:
        pk, _, _ = resolve_project_key(project)
        proj_filter = pk or project

    active = engine.list_notes(
        status="active",
        scope=scope if (scope and scope != "all") else None,
        project=proj_filter,
    )
    if engine.flat_layout:
        # Never mutate source-anchored errata pins during automated memory consolidation
        eligible = [n for n in active if n.kind != "errata"]
    else:
        eligible = list(active)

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
            "lint": lint_report,
            "noop": True,
        }

    caller = llm_fn
    if caller is None:
        rt = resolve_console_llm_params(config_dir=config_dir)
        eff_proto = protocol or rt["protocol"]
        eff_base = base_url or rt["base_url"]
        eff_key = api_key or rt["api_key"]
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

        by_id = {n.note_id: n for n in b_notes}
        sys_p, usr_p = _build_dream_prompts(b_label, b_notes)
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
            m_pinned = bool(m.get("pinned")) if isinstance(m.get("pinned"), bool) else any(sn.pinned for sn in src_notes)

            merged_source_ids.update(src_ids)
            if dry_run:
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

            new_note, _meta = engine.save(
                merged_text,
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
                auto_merge=False,
            )
            for sid in src_ids:
                if engine.update_status(
                    sid,
                    "superseded",
                    superseded_by=new_note.note_id,
                    consolidated_into=new_note.note_id,
                    reason=f"dream-merged into {new_note.note_id}",
                ):
                    superseded_ids.append(sid)
            merged_out.append({
                "bucket": b_label,
                "new_id": new_note.note_id,
                "source_ids": src_ids,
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
                engine.update_note(
                    nid,
                    triggers=new_trigs,
                    entities=new_ents,
                    tags=new_tags,
                )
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

    return {
        "dry_run": dry_run,
        "processed_notes": len(eligible),
        "buckets": total_b,
        "enriched": enriched_out,
        "merged": merged_out,
        "superseded_ids": superseded_ids,
        "conflicts": conflicts_out,
        "errors": errors,
        "lint": lint_report,
        "core_path": str(engine._core_path) if not engine.flat_layout else "",
    }
