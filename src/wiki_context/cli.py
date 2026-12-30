"""Unified CLI (`wctx` / `wiki-context`) for initializing, syncing, indexing,
compiling, linting, querying, benchmarking, and serving knowledge vaults.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from pathlib import Path

from . import __version__
from .admin_auth import AdminAuthStore
from .compiler import compile_vault, generate_domain_profile
from .config import VaultConfig, is_private_vault, load_domain_profile
from .console import (
    DINGTALK_SYNC_SOURCE_TYPES,
    ConsoleState,
    build_standalone_gateway_context,
    load_console_vault_map,
    probe_remote_gateway,
    run_console,
)
from .discovery import LanDiscoveryResponder
from .eval_harness import evaluate_vault
from .freshness import check_vault_freshness, snapshot_wiki_hashes
from .gateway import MultiVaultGateway, TokenRegistry, create_http_server, parse_vault_specs, selftest_gateway
from .indexer import check_index, rebuild_index
from .lint import lint_vault
from .mcp_server import KBService, run_stdio_server, scrub_secrets, selftest_mcp
from .memory import (
    MemoryEngine,
    MemoryStore,
    VALID_MEMORY_KINDS,
    resolve_project_key,
    resolve_project_local_path,
)
from .memory_mcp import resolve_config_dir, run_memory_stdio_server, selftest_memory_mcp
from .ops import install_service, render_service_definition, run_doctor, service_status, uninstall_service
from .remote_stdio import run_bridge
from .scaffold import init_vault, mount_source_folder, relink_source_path, unmount_source_folder
from .search import BM25Index, route
from .sync import sync_vault
from .time_utils import to_shanghai_iso
from .synonym_miner import mine_synonyms


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="wctx",
        description="wiki-context: Deterministic Context Engine for AI Agents",
    )
    p.add_argument("-V", "--version", action="version", version=f"wiki-context {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize a new four-layer knowledge vault")
    p_init.add_argument("path", help="Target directory for the new vault workspace")
    p_init.add_argument("--name", help="Human-readable vault name")
    p_init.add_argument("--layout", choices=["en", "zh"], default="en", help="Directory naming preset (default: en)")
    p_init.add_argument("--source-dir", help="Optional read-only external source folder (zero-invasion managed mode)")
    p_init.add_argument("--dry-run", action="store_true", help="Preview files without writing")

    # mount / unmount / relink (external read-only source management)
    p_mnt = sub.add_parser("mount", help="Zero-copy read-only mount an external source folder into a vault")
    p_mnt.add_argument("source_dir", help="External source directory to mount read-only")
    p_mnt.add_argument("--vault", default=".", help="Vault workspace root path (default: .)")
    p_mnt.add_argument("--name", help="Optional virtual subfolder name under sources/")
    p_mnt.add_argument("--no-sync", action="store_true", help="Update vault.json without running sync immediately")

    p_umnt = sub.add_parser("unmount", help="Remove a mounted external source folder from a vault")
    p_umnt.add_argument("mount_name", help="Mount name to remove")
    p_umnt.add_argument("--vault", default=".", help="Vault workspace root path (default: .)")
    p_umnt.add_argument("--keep-mirrors", action="store_true", help="Keep derived mirrors instead of purging them")

    p_rel = sub.add_parser("relink", help="Update external sources_path or a mount path after moving/renaming a folder")
    p_rel.add_argument("new_source_dir", help="New directory path for the moved/renamed source folder")
    p_rel.add_argument("--vault", default=".", help="Vault workspace root path (default: .)")
    p_rel.add_argument("--mount", help="Optional mount name to relink (default: primary sources_path)")
    p_rel.add_argument("--no-sync", action="store_true", help="Update vault.json without running sync immediately")

    # sync
    p_sync = sub.add_parser("sync", help="Incrementally extract raw sources into Markdown mirrors & rebuild FTS5")
    p_sync.add_argument("--vault", default=".", help="Vault root path (default: .)")
    p_sync.add_argument("--source", help="Convert a single specific source file")
    p_sync.add_argument("--list", action="store_true", help="List pending changes without converting")
    p_sync.add_argument("--force", action="store_true", help="Re-extract even if SHA-256 is unchanged")
    p_sync.add_argument("--all-images", action="store_true", help="Include image files via VLM/OCR/visual-asset provider")
    p_sync.add_argument("--ocr-cmd", help="External OCR command template (e.g. 'marker_single {input}')")
    p_sync.add_argument("--asr-cmd", help="External ASR command template for audio/video (or set WCTX_ASR_CMD)")
    p_sync.add_argument("--enrich", choices=["sync", "async", "none"], default="sync", help="Visual/OCR enrichment mode (default: sync)")
    p_sync.add_argument("--enrich-profile", choices=["vlm_guarded", "tiered_http", "skeleton_only"], default=None, help="Override vault enrich_profile")

    # enrich
    p_enr = sub.add_parser("enrich", help="Drain async OCR/VLM visual enrichment queue for a vault")
    p_enr.add_argument("--vault", default=".", help="Vault root path (default: .)")
    p_enr.add_argument("--once", action="store_true", help="Reconcile and drain queue once, then exit")
    p_enr.add_argument("--profile", choices=["vlm_guarded", "tiered_http", "skeleton_only"], default=None, help="Override vault enrich_profile")
    p_enr.add_argument("--max-batches", type=int, default=0, help="Maximum batches to process (0 = all due)")
    p_enr.add_argument("--no-rebuild", action="store_true", help="Skip forced FTS5 rebuild after committing pages")

    # index
    p_idx = sub.add_parser("index", help="Build or verify the versioned SQLite FTS5 index")
    p_idx.add_argument("--vault", default=".", help="Vault root path")
    p_idx.add_argument("--check", action="store_true", help="Verify index integrity without writing")
    p_idx.add_argument("--deep", action="store_true", help="Verify full SHA-256 and JSONL line framing")
    p_idx.add_argument("--force", action="store_true", help="Force full index rebuild")

    # search
    p_srch = sub.add_parser("search", help="Run fine-grained BM25/FTS5 search or route classification")
    p_srch.add_argument("--vault", default=".", help="Vault root path")
    p_srch.add_argument("-q", "--query", required=True, help="Search query or question")
    p_srch.add_argument("-k", type=int, default=5, help="Top-K hits (default: 5)")
    p_srch.add_argument("--kind", choices=["section", "page", "wiki"], help="Filter unit type")
    p_srch.add_argument("--route", action="store_true", help="Only classify query complexity (fact vs complex)")

    # context
    p_ctx = sub.add_parser("context", help="Assemble a one-shot citation-anchored Context Pack")
    p_ctx.add_argument("--vault", default=".", help="Vault root path")
    p_ctx.add_argument("-q", "--question", required=True, help="Natural-language question")
    p_ctx.add_argument("--expand", nargs="*", help="Optional expanded canonical terms")
    p_ctx.add_argument("--max-tokens", type=int, help="Token budget override (1000-8000)")
    p_ctx.add_argument("--project", default="", help="Current workspace path or project key (enables project-scoped cross-project memory fusion)")
    p_ctx.add_argument("--json", action="store_true", help="Output structured JSON instead of Markdown")

    # lint
    p_lint = sub.add_parser("lint", help="Run mechanical health checks on Wiki links, catalog, and sources")
    p_lint.add_argument("--vault", default=".", help="Vault root path")
    p_lint.add_argument("--json", action="store_true", help="Output JSON report")

    # freshness
    p_fresh = sub.add_parser("freshness", help="Check or snapshot SHA-256 source_hashes on Wiki pages")
    p_fresh.add_argument("action", choices=["check", "snapshot"], nargs="?", default="check")
    p_fresh.add_argument("--vault", default=".", help="Vault root path")
    p_fresh.add_argument("--page", help="Specific Wiki page name for snapshot")
    p_fresh.add_argument("--only-stale", action="store_true", help="Only list stale/missing pages")

    # compile
    p_comp = sub.add_parser("compile", help="Offline AI Librarian: compile unindexed mirrors & refresh stale Wiki pages")
    p_comp.add_argument("--vault", default=".", help="Vault root path")
    p_comp.add_argument("--model", help="Model ID (or set WCTX_MODEL)")
    p_comp.add_argument("--base-url", help="API base URL (or set WCTX_BASE_URL)")
    p_comp.add_argument("--protocol", choices=["openai", "anthropic"], default="openai")
    p_comp.add_argument("--max-items", type=int, default=0, help="Max pages to compile in one batch (0 = all pending, default: 0)")
    p_comp.add_argument("--workers", type=int, help="Concurrent LLM worker count (default from vault.json or 4)")
    p_comp.add_argument("--max-tokens", type=int, help="Max completion tokens per page (default from vault.json or 4096)")
    p_comp.add_argument("--disable-thinking", action="store_true", default=None, help="Send enable_thinking=false for thinking models")
    p_comp.add_argument("--project-rollup", action=argparse.BooleanOptionalAction, default=None, help="Synthesize large SVN projects into one overview page (default: on)")
    p_comp.add_argument("--skip-csv", action=argparse.BooleanOptionalAction, default=None, help="Skip raw CSV/TSV files from AI compilation (kept in FTS5; default: on)")
    p_comp.add_argument(
        "--overwrite-reviewed",
        action="store_true",
        help="Allow refreshing stale pages marked status: reviewed (refreshed pages reset to status: draft for re-review)",
    )
    p_comp.add_argument("--dry-run", action="store_true", help="Show pending mirrors and stale pages without calling LLM")

    # serve (stdio MCP)
    p_srv = sub.add_parser("serve", help="Start local stdio MCP server (for Claude Code, Codex, Cursor, DSH)")
    p_srv.add_argument("--vault", default=".", help="Vault root path")
    p_srv.add_argument("--test", action="store_true", help="Run protocol & security self-test and exit")

    # hub (unified read-only multi-vault stdio MCP)
    p_hub = sub.add_parser("hub", help="Unified read-only multi-vault Knowledge Hub MCP (`wiki-kb`)")
    hub_sub = p_hub.add_subparsers(dest="hub_action", required=True)
    p_h_serve = hub_sub.add_parser("serve", help="Run stdio MCP server (`wiki-kb`)")
    p_h_serve.add_argument("--config-dir", help="Config directory containing console.json (default: ~/.wiki-context)")

    # gateway (multi-user Streamable HTTP MCP + REST)
    p_gw = sub.add_parser("gateway", help="Start multi-user, multi-vault HTTP MCP + REST context gateway")
    p_gw.add_argument(
        "--vault",
        action="append",
        default=[],
        help="Vault path or `id=path` (repeatable; defaults to vaults registered in ~/.wiki-context/console.json)",
    )
    p_gw.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    p_gw.add_argument("--port", type=int, default=8090, help="Bind port (default: 8090)")
    p_gw.add_argument("--token-file", help="Path to hot-reloaded JSON token & ACL config (defaults to ~/.wiki-context/tokens.json if present)")
    p_gw.add_argument("--config-dir", help="Console config directory when loading vaults/tokens automatically")
    p_gw.add_argument("--lan-discovery", action="store_true", help="Respond to LAN UDP discovery probes (48765/udp)")
    p_gw.add_argument("--test", action="store_true", help="Run gateway HTTP self-test and exit")

    # bridge (local stdio -> remote HTTP MCP)
    p_br = sub.add_parser("bridge", help="Local stdio -> remote Streamable HTTP MCP bridge")
    p_br.add_argument("--url", help="Remote `/mcp` endpoint URL (or WCTX_REMOTE_URL)")
    p_br.add_argument("--token", help="Bearer token (or WCTX_TOKEN)")
    p_br.add_argument(
        "--vault",
        help="Local ID of a remote vault registered via `wctx remote add/pair`; URL and token are resolved from wctx's own store",
    )
    p_br.add_argument("--config-dir", help="Console & token storage directory (default: ~/.wiki-context)")

    # remember (Layer-4 operational memory & errata)
    p_rem = sub.add_parser("remember", help="Record an operational insight or source-anchored errata note into Layer-4")
    p_rem.add_argument("--vault", default=".", help="Vault root path")
    p_rem.add_argument("-t", "--text", required=True, help="Fact, troubleshooting note, or errata text")
    p_rem.add_argument("--kind", choices=sorted(VALID_MEMORY_KINDS), default="insight")
    p_rem.add_argument("--source", action="append", default=[], help="Related primary source path (repeatable)")
    p_rem.add_argument("--tag", action="append", default=[], help="Topic tag (repeatable)")
    p_rem.add_argument("--trigger", action="append", default=[], help="Alternative retrieval trigger/alias (repeatable)")
    p_rem.add_argument("--why", default="", help="Reason or provenance note")
    p_rem.add_argument("--author", default="cli", help="Author identifier")

    # notes (inspect / archive / import Layer-4 memory notes)
    p_notes = sub.add_parser("notes", help="List, archive (forget), or import Layer-4 operational memory notes")
    p_notes.add_argument("action", choices=["list", "forget", "import"], nargs="?", default="list")
    p_notes.add_argument("--vault", default=".", help="Vault root path")
    p_notes.add_argument("--status", choices=["active", "superseded", "consolidated", "archived", "all"], default="active")
    p_notes.add_argument("--id", help="Note ID for `forget`")
    p_notes.add_argument("--file", help="JSON file path for `import` (e.g. exported magpie-memory items)")

    # memory (unified global/project/vault agent memory v2)
    p_mem = sub.add_parser("memory", help="Manage & serve unified Agent Memory v2 (global/project/vault)")
    mem_sub = p_mem.add_subparsers(dest="mem_action", required=True)

    p_m_serve = mem_sub.add_parser("serve", help="Run stdio MCP server (`wiki-memory`)")
    p_m_serve.add_argument("--config-dir", help="Config & global memory directory (default: ~/.wiki-context)")
    p_m_serve.add_argument("--test", action="store_true", help="Run self-test and exit")

    p_m_save = mem_sub.add_parser("save", help="Save, update, or supersede a memory")
    p_m_save.add_argument("-t", "--text", required=True, help="Self-contained memory text")
    p_m_save.add_argument("--kind", choices=sorted(VALID_MEMORY_KINDS), help="Memory kind")
    p_m_save.add_argument("--scope", choices=["global", "project", "agent", "vault"], help="Memory scope")
    p_m_save.add_argument("--project", help="Project path or canonical key")
    p_m_save.add_argument("--trigger", action="append", default=[], help="Colloquial trigger/alias (repeatable)")
    p_m_save.add_argument("--entity", action="append", default=[], help="Entity name (repeatable)")
    p_m_save.add_argument("--tag", action="append", default=[], help="Tag (repeatable)")
    p_m_save.add_argument("--source", action="append", default=[], help="Related vault source/wiki path (repeatable)")
    p_m_save.add_argument("--why", default="", help="Reason or correction context")
    p_m_save.add_argument("--rejected-option", action="append", default=[], help="Rejected alternative for decision episodes (repeatable)")
    p_m_save.add_argument("--pinned", action="store_true", default=None, help="Pin into Core Memory")
    p_m_save.add_argument("--expires-at", default="", help="ISO-8601 expiration timestamp (Asia/Shanghai, +08:00)")
    p_m_save.add_argument("--occurred-start", default="", help="Optional event occurrence start (ISO-8601 or YYYY-MM-DD)")
    p_m_save.add_argument("--occurred-end", default="", help="Optional event occurrence end (ISO-8601 or YYYY-MM-DD)")
    p_m_save.add_argument("--id", default="", help="Existing ID to update in-place")
    p_m_save.add_argument("--supersedes", default="", help="Existing ID replaced by this memory")
    p_m_save.add_argument("--no-auto-supersede", action="store_true", help="Do not auto-supersede detected outdated facts")
    p_m_save.add_argument("--session-id", default="", help="Optional session ID for corroboration deduplication")
    p_m_save.add_argument("--author", default="cli", help="Author identifier")
    p_m_save.add_argument("--vault", help="Target a specific vault instead of global memory")
    p_m_save.add_argument("--config-dir", help="Config directory when using global memory")

    p_m_rec = mem_sub.add_parser("recall", help="Recall or list memories via FTS5 + Core priority")
    p_m_rec.add_argument("query", nargs="?", default="", help="Search query (omit to list Core + project memories)")
    p_m_rec.add_argument("--scope", choices=["auto", "global", "project", "agent", "vault", "all"], default="auto")
    p_m_rec.add_argument("--project", help="Project path or canonical key")
    p_m_rec.add_argument("--kind", choices=sorted(VALID_MEMORY_KINDS))
    p_m_rec.add_argument("--tag", action="append", default=[])
    p_m_rec.add_argument("--limit", type=int, default=12)
    p_m_rec.add_argument("--include-history", action="store_true")
    p_m_rec.add_argument("--include-dormant", action="store_true", help="Include auto-dormant (>90d / deleted-dir) projects")
    p_m_rec.add_argument("--min-score", type=float, default=None, help="Minimum relevance score threshold")
    p_m_rec.add_argument("--as-of", default="", help="Point-in-time snapshot (ISO-8601 or YYYY-MM-DD)")
    p_m_rec.add_argument("--time-from", default="", help="Inclusive event window start (ISO-8601 or YYYY-MM-DD)")
    p_m_rec.add_argument("--time-to", default="", help="Inclusive event window end (ISO-8601 or YYYY-MM-DD)")
    p_m_rec.add_argument("--vault", help="Query a specific vault instead of global memory")
    p_m_rec.add_argument("--config-dir", help="Config directory when using global memory")

    p_m_fgt = mem_sub.add_parser("forget", help="Archive an outdated or mistaken memory")
    p_m_fgt.add_argument("--id", required=True, help="Memory ID")
    p_m_fgt.add_argument("--reason", default="", help="Optional archival reason")
    p_m_fgt.add_argument("--vault", help="Target a specific vault instead of global memory")
    p_m_fgt.add_argument("--config-dir", help="Config directory when using global memory")

    p_m_lst = mem_sub.add_parser("list", help="List memories by status/scope/kind")
    p_m_lst.add_argument("--status", choices=["active", "superseded", "consolidated", "archived", "all"], default="active")
    p_m_lst.add_argument("--scope", choices=["global", "project", "agent", "vault", "all"], default="all")
    p_m_lst.add_argument("--project", help="Filter by project key")
    p_m_lst.add_argument("--kind", choices=sorted(VALID_MEMORY_KINDS))
    p_m_lst.add_argument(
        "--sort",
        choices=["default", "updated_desc", "updated_asc", "created_desc", "created_asc"],
        default="default",
        help="Sort order (default: pinned/importance/updated, or by updated/created time)",
    )
    p_m_lst.add_argument("--vault", help="Target a specific vault instead of global memory")
    p_m_lst.add_argument("--config-dir", help="Config directory when using global memory")

    p_m_lint = mem_sub.add_parser("lint", help="Mechanical audit, TTL expiration, SQLite rebuild & CORE.md refresh")
    p_m_lint.add_argument("--no-expire", action="store_true", help="Do not auto-archive expired TTL memories")
    p_m_lint.add_argument("--dormant-days", type=int, default=90, help="Inactivity days threshold for auto-dormancy (default: 90)")
    p_m_lint.add_argument("--no-project-lifecycle", action="store_true", help="Do not persist project dormancy transitions")
    p_m_lint.add_argument("--vault", help="Target a specific vault instead of global memory")
    p_m_lint.add_argument("--config-dir", help="Config directory when using global memory")

    p_m_proj = mem_sub.add_parser("projects", help="Inspect, archive, mark dormant, or reactivate project memory scopes")
    p_m_proj.add_argument(
        "projects_action",
        choices=["list", "archive", "dormant", "activate"],
        nargs="?",
        default="list",
    )
    p_m_proj.add_argument("target_project", nargs="?", default="", help="Project key, path, or display name")
    p_m_proj.add_argument("--project", default="", help="Project key, path, or display name override")
    p_m_proj.add_argument("--reason", default="", help="Optional lifecycle transition reason")
    p_m_proj.add_argument("--dormant-days", type=int, default=90, help="Inactivity days threshold (default: 90)")
    p_m_proj.add_argument("--config-dir", help="Config directory (default: ~/.wiki-context)")

    p_m_imp = mem_sub.add_parser("import", help="Import JSON memories (e.g. magpie-memory export)")
    p_m_imp.add_argument("--file", required=True, help="JSON file path")
    p_m_imp.add_argument("--vault", help="Target a specific vault instead of global memory")
    p_m_imp.add_argument("--config-dir", help="Config directory when using global memory")

    p_m_core = mem_sub.add_parser("core", help="Print rendered CORE.md summary")
    p_m_core.add_argument("--config-dir", help="Config directory (default: ~/.wiki-context)")

    p_m_sync = mem_sub.add_parser("sync-clients", help="Enable and sync `wiki-memory` MCP into local AI clients")
    p_m_sync.add_argument("--client", action="append", default=[], help="Specific client ID(s) to sync (default: all detected)")
    p_m_sync.add_argument("--disable", action="store_true", help="Disable global `wiki-memory` auto-sync")
    p_m_sync.add_argument("--config-dir", help="Config directory (default: ~/.wiki-context)")

    p_m_dream = mem_sub.add_parser("dream", help="Sleep-time LLM memory consolidation (enrich triggers, merge duplicates, detect conflicts)")
    p_m_dream.add_argument("--dry-run", action="store_true", help="Preview consolidation plan without modifying files")
    p_m_dream.add_argument("--scope", choices=["global", "project", "agent", "vault", "all"], default="all")
    p_m_dream.add_argument("--project", help="Filter to a specific project path or key")
    p_m_dream.add_argument("--max-notes", type=int, default=80, help="Max active notes per dream pass")
    p_m_dream.add_argument("--model", help="Override LLM model")
    p_m_dream.add_argument("--base-url", help="Override LLM base URL")
    p_m_dream.add_argument("--api-key", help="Override LLM API key")
    p_m_dream.add_argument("--protocol", choices=["openai", "anthropic"], help="LLM API protocol")
    p_m_dream.add_argument("--portrait", action="store_true", help="Also refresh standalone read-only PORTRAIT.md")
    p_m_dream.add_argument("--vault", help="Target a specific vault instead of global memory")
    p_m_dream.add_argument("--config-dir", help="Config directory (default: ~/.wiki-context)")

    p_m_portrait = mem_sub.add_parser("portrait", help="Inspect or generate standalone read-only PORTRAIT.md")
    p_m_portrait.add_argument("--generate", action="store_true", help="Synthesize PORTRAIT.md from confirmed memories")
    p_m_portrait.add_argument("--dry-run", action="store_true", help="Preview portrait without writing PORTRAIT.md")
    p_m_portrait.add_argument("--force", action="store_true", help="Force re-evaluation of all confirmed notes")
    p_m_portrait.add_argument("--no-llm", action="store_true", help="Use deterministic zero-LLM summary fallback")
    p_m_portrait.add_argument("--model", help="Override LLM model")
    p_m_portrait.add_argument("--base-url", help="Override LLM base URL")
    p_m_portrait.add_argument("--api-key", help="Override LLM API key")
    p_m_portrait.add_argument("--protocol", choices=["openai", "anthropic"], help="LLM API protocol")
    p_m_portrait.add_argument("--config-dir", help="Config directory (default: ~/.wiki-context)")

    p_m_inbox = mem_sub.add_parser("inbox", help="Inspect, approve, or reject isolated .inbox/ memory candidates")
    p_m_inbox.add_argument("inbox_action", choices=["list", "approve", "reject"], nargs="?", default="list")
    p_m_inbox.add_argument("target_id", nargs="?", default="", help="Candidate inbox ID to approve or reject")
    p_m_inbox.add_argument("--id", default="", help="Candidate inbox ID override")
    p_m_inbox.add_argument("--supersedes", default="", help="Explicit old memory ID to supersede on approve")
    p_m_inbox.add_argument("--no-auto-supersede", action="store_true", help="Disable auto-supersede during inbox approval")
    p_m_inbox.add_argument("--reason", default="", help="Optional rejection reason")
    p_m_inbox.add_argument("--vault", help="Target a specific vault instead of global memory")
    p_m_inbox.add_argument("--config-dir", help="Config directory (default: ~/.wiki-context)")

    p_m_cfl = mem_sub.add_parser("conflicts", help="List or resolve write-time memory conflicts")
    p_m_cfl.add_argument("conflicts_action", choices=["list", "resolve"], nargs="?", default="list")
    p_m_cfl.add_argument("target_conflict", nargs="?", default="", help="Conflict ID for `resolve`")
    p_m_cfl.add_argument("--id", default="", help="Conflict ID override")
    p_m_cfl.add_argument("--decision", choices=["replace", "coexist", "discard_new"], help="Resolution decision")
    p_m_cfl.add_argument("--status", choices=["open", "resolved", "all"], default="open")
    p_m_cfl.add_argument("--project", default="", help="Filter by project key or name")
    p_m_cfl.add_argument("--reason", default="", help="Optional resolution reason")
    p_m_cfl.add_argument("--vault", help="Target a specific vault instead of global memory")
    p_m_cfl.add_argument("--config-dir", help="Config directory (default: ~/.wiki-context)")

    p_m_rebuild = mem_sub.add_parser("rebuild", help="Rebuild .index/memory.sqlite losslessly from Markdown")
    p_m_rebuild.add_argument("--vault", help="Target a specific vault instead of global memory")
    p_m_rebuild.add_argument("--config-dir", help="Config directory (default: ~/.wiki-context)")

    p_m_harv = mem_sub.add_parser(
        "harvest",
        help="Incrementally harvest memory candidates from Claude/Codex/DSH/Git into .inbox/",
    )
    p_m_harv.add_argument("--claude-transcript", default="", help="Path to a Claude Code JSONL transcript")
    p_m_harv.add_argument("--codex-dir", default="", help="Path to Codex sessions directory (default: ~/.codex/sessions)")
    p_m_harv.add_argument("--dsh-dir", default="", help="Path to DeepSeek Harness sessions directory (default: ~/.dsh/sessions)")
    p_m_harv.add_argument("--git-repo", default="", help="Path to a Git repository to scan commit history")
    p_m_harv.add_argument("--project", default="", help="Optional workspace path or canonical project key")
    p_m_harv.add_argument("--max-files", type=int, default=20, help="Max recent session files to scan per channel (default: 20)")
    p_m_harv.add_argument("--no-llm", action="store_true", help="Disable LLM extraction and use zero-LLM heuristic fallback")
    p_m_harv.add_argument("--dry-run", action="store_true", help="Preview extracted candidates without writing or advancing cursor")
    p_m_harv.add_argument("--config-dir", help="Config directory (default: ~/.wiki-context)")

    # synonyms (auto-mine domain glossaries & acronyms)
    p_syn = sub.add_parser("synonyms", help="Mine bilingual glossary tables & inline acronyms into synonyms.json")
    p_syn.add_argument("action", choices=["mine"], nargs="?", default="mine")
    p_syn.add_argument("--vault", default=".", help="Vault root path")
    p_syn.add_argument("--apply", action="store_true", help="Write discovered groups into synonyms.json")
    p_syn.add_argument("--clean", action="store_true", help="Remove noisy unit/fragment entries from existing synonyms.json")

    # profile (inspect or AI-generate vault domain profile)
    p_prof = sub.add_parser("profile", help="Inspect or AI-generate a vault's domain profile in vault.json")
    p_prof.add_argument("--vault", default=".", help="Vault root path")
    p_prof.add_argument("--generate", action="store_true", help="Synthesize or refresh domain profile via configured LLM")
    p_prof.add_argument("--force", action="store_true", help="Force regeneration even if up-to-date or manually locked")

    # eval (quantitative retrieval & guardrail benchmark)
    p_eval = sub.add_parser("eval", help="Benchmark Strict Recall, MRR, Latency, and Anti-Hallucination Guardrails")
    p_eval.add_argument("--vault", default=".", help="Vault root path")
    p_eval.add_argument("--questions", help="Optional gold QA JSON path (auto-generates smoke suite if omitted)")
    p_eval.add_argument("--json", action="store_true", help="Print full JSON report")

    # ui / console (Web Control Console + Embedded Multi-Vault Gateway)
    p_ui = sub.add_parser(
        "ui",
        aliases=["console"],
        help="Launch the Web Control Console for vault onboarding, tokens/ACL, MCP client configs & memory",
    )
    p_ui.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_ui.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    p_ui.add_argument("--config-dir", help="Console & token storage directory (default: ~/.wiki-context)")
    p_ui.add_argument("--vault", action="append", default=[], help="Extra vault spec `path` or `id=path` to register")
    p_ui.add_argument("--no-browser", action="store_true", help="Do not auto-open browser window on startup")
    p_ui.add_argument("--allow-remote-admin", action="store_true", help="Allow binding admin UI to non-loopback host")
    p_ui.add_argument("--sidecar", action="store_true", help="Run in desktop sidecar mode (prints WCTX_READY <port> <pid>)")
    p_ui.add_argument("--watch-stdin-eof", action="store_true", help="Exit cleanly when stdin closes (parent process watchdog)")

    # doctor (environment & setup diagnostic)
    p_doc = sub.add_parser("doctor", help="Check Python, wctx PATH, poppler/PDF tools, AI clients & ports")
    p_doc.add_argument("--config-dir", help="Console & token storage directory (default: ~/.wiki-context)")
    p_doc.add_argument("--json", action="store_true", help="Print full JSON diagnostic report")
    p_doc.add_argument(
        "--probe-tls",
        action="store_true",
        help="Handshake-test the configured LLM host to prove the trust store works (no token spend)",
    )

    # service (background daemon helper for launchd / systemd --user)
    p_svc = sub.add_parser("service", help="Render, install, inspect, or remove a background daemon (launchd / systemd)")
    p_svc.add_argument("action", choices=["status", "render", "install", "uninstall"], nargs="?", default="status")
    p_svc.add_argument("--target", choices=["ui", "gateway"], default="gateway", help="Daemon mode (default: gateway)")
    p_svc.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_svc.add_argument("--port", type=int, help="Bind port (default: 8765 for ui, 8090 for gateway)")
    p_svc.add_argument("--config-dir", help="Console & token storage directory (default: ~/.wiki-context)")
    p_svc.add_argument("--vault", action="append", default=[], help="Vault path or `id=path` (repeatable)")
    p_svc.add_argument("--token-file", help="Path to JSON token & ACL config (gateway target)")
    p_svc.add_argument("--allow-remote-admin", action="store_true", help="Allow non-loopback bind when --target ui")
    p_svc.add_argument("--dry-run", action="store_true", help="Preview service changes without writing or loading")
    p_svc.add_argument("--json", action="store_true", help="Print structured JSON output")

    # remote (connect Computer B directly to Computer A's gateway + auto-configure local AI clients)
    p_remote = sub.add_parser(
        "remote",
        help="Connect to a remote wiki-context gateway (URL + Token) and auto-mount into local AI clients",
    )
    p_remote.add_argument("action", choices=["list", "probe", "add", "pair", "remove"], nargs="?", default="list")
    p_remote.add_argument("code", nargs="?", help="One-time pairing code (wctx1_...) for action=pair (or WCTX_PAIR_CODE)")
    p_remote.add_argument("--label", help="Device label shown on the provider side for action=pair (default: hostname)")
    p_remote.add_argument("--allow-loopback", action="store_true", help=argparse.SUPPRESS)
    p_remote.add_argument("--url", help="Remote gateway address, e.g. http://192.168.1.25:8090")
    p_remote.add_argument("--token", help="Bearer token issued by remote gateway (wctx_...)")
    p_remote.add_argument("--vault", action="append", default=[], help="Specific remote vault ID(s) to mount (default: all authorized)")
    p_remote.add_argument("--id", help="Local vault ID to remove when action=remove")
    p_remote.add_argument("--no-sync-clients", action="store_true", help="Register remote vaults without auto-writing local AI client configs")
    p_remote.add_argument("--config-dir", help="Console & token storage directory (default: ~/.wiki-context)")

    # admin (manage remote Web Console username/password auth)
    p_adm = sub.add_parser("admin", help="Manage remote Web Console administrator username/password login")
    adm_sub = p_adm.add_subparsers(dest="action", required=True)
    p_ast = adm_sub.add_parser("status", help="Show admin account status (no secrets)")
    p_ast.add_argument("--config-dir", help="Console config directory (default: ~/.wiki-context)")
    p_ast.add_argument("--json", action="store_true", help="Print JSON output")

    p_arst = adm_sub.add_parser("reset-password", help="Reset Web Console admin account back to root / 1234 (must change on login)")
    p_arst.add_argument("--config-dir", help="Console config directory (default: ~/.wiki-context)")
    p_arst.add_argument("--json", action="store_true", help="Print JSON output")

    p_aset = adm_sub.add_parser("set-password", help="Set a new Web Console admin password directly")
    p_aset.add_argument("--username", help="Optional new admin username (default: keep current)")
    p_aset.add_argument("--password", help="New password (if omitted, prompts interactively via getpass)")
    p_aset.add_argument("--config-dir", help="Console config directory (default: ~/.wiki-context)")
    p_aset.add_argument("--json", action="store_true", help="Print JSON output")

    # hook (SessionStart & lifecycle hook runner for AI clients)
    p_hook = sub.add_parser("hook", help="Run lifecycle hook for AI clients (agy, claude, claude-harvest, dsh, print)")
    p_hook.add_argument("target", choices=["agy", "claude", "claude-harvest", "dsh", "print"], help="Hook output format")
    p_hook.add_argument("--config-dir", help="Console & memory config directory (default: ~/.wiki-context)")
    p_hook.add_argument("--project", help="Explicit workspace path or project key override")

    # dingtalk (headless sync, status, local read-only stdio MCP, client wiring, digest)
    p_dt = sub.add_parser(
        "dingtalk",
        help="DingTalk integration: status, headless sync, local read-only stdio MCP (`wiki-dingtalk`), clients, digests",
    )
    dt_sub = p_dt.add_subparsers(dest="dingtalk_action", required=True)

    p_dt_st = dt_sub.add_parser("status", help="Inspect DingTalk binary, auth state, and connected vaults")
    p_dt_st.add_argument("--config-dir", help="wctx config directory containing console.json (default: ~/.wiki-context)")
    p_dt_st.add_argument("--dws-home", help="Explicit isolated dws home directory (never overrides --config-dir)")

    p_dt_sync = dt_sub.add_parser("sync", help="Headlessly sync connected DingTalk vault(s) without starting Console UI")
    dt_sync_grp = p_dt_sync.add_mutually_exclusive_group(required=True)
    dt_sync_grp.add_argument("--vault", help="Specific registered vault ID to sync")
    dt_sync_grp.add_argument("--all", action="store_true", help="Sync all registered DingTalk vaults sequentially")
    p_dt_sync.add_argument("--force", action="store_true", help="Force re-sync ignoring incremental checkpoints")
    p_dt_sync.add_argument("--config-dir", help="wctx config directory containing console.json (default: ~/.wiki-context)")
    p_dt_sync.add_argument("--dws-home", help="Explicit isolated dws home directory (never overrides --config-dir)")

    p_dt_srv = dt_sub.add_parser("serve", help="Run local read-only stdio MCP server (`wiki-dingtalk`, DWS_ALLOW_SEND=0)")
    p_dt_srv.add_argument("--config-dir", help="wctx config directory containing console.json (default: ~/.wiki-context)")
    p_dt_srv.add_argument("--dws-home", help="Explicit isolated dws home directory (never overrides --config-dir)")

    p_dt_cli = dt_sub.add_parser("sync-clients", help="Opt-in write or remove `wiki-dingtalk` in detected local AI clients")
    p_dt_cli.add_argument("--disable", action="store_true", help="Remove `wiki-dingtalk` from detected AI clients")
    p_dt_cli.add_argument("--config-dir", help="wctx config directory containing console.json (default: ~/.wiki-context)")
    p_dt_cli.add_argument("--dws-home", help="Explicit isolated dws home directory (never overrides --config-dir)")

    p_dt_dig = dt_sub.add_parser("digest", help="Generate isolated periodic LLM digests under `<wiki_dir>/digests/`")
    p_dt_dig.add_argument("--vault", required=True, help="Registered vault ID or vault directory path")
    p_dt_dig.add_argument("--period", choices=["weekly", "monthly"], default="weekly", help="Digest period (default: weekly)")
    p_dt_dig.add_argument("--min-messages", type=int, default=5, help="Minimum messages per group digest (default: 5)")
    p_dt_dig.add_argument("--dry-run", action="store_true", help="Preview digest plan without invoking LLM or writing files")
    p_dt_dig.add_argument("--config-dir", help="wctx config directory containing console.json (default: ~/.wiki-context)")

    # rp-export (export Axure RP .rp prototype to interactive HTML / per-page SVGs)
    p_rp = sub.add_parser("rp-export", help="Export an Axure RP (.rp) prototype to offline HTML and/or per-page SVG files")
    p_rp.add_argument("input", help="Path to source .rp file")
    p_rp.add_argument("-o", "--output", required=True, help="Output file (.html/.svg) or directory")
    p_rp.add_argument("--format", choices=["html", "svg", "both"], default="html", help="Export format (default: html)")
    p_rp.add_argument("--page", type=int, default=None, help="Optional 0-based page index (for single-page SVG/HTML export)")

    return p


def _resolve_remote_bridge_target(vault_id: str, config_dir: str | None) -> tuple[str, str]:
    """Resolve (mcp_url, token) for a registered remote vault without exposing the token on argv."""
    st = ConsoleState(config_dir=config_dir, enable_watcher=False)
    try:
        rec = st.get_vault_record(vault_id)
        if rec.get("kind") != "remote":
            raise ValueError(f"知识库 '{vault_id}' 不是远程知识库，本地库请使用 `wctx serve`")
        gw = str(rec.get("gateway_url") or "").rstrip("/")
        rvid = str(rec.get("remote_vault_id") or vault_id)
        token = st.get_remote_token(vault_id)
        if not gw or not token:
            raise ValueError(f"远程知识库 '{vault_id}' 缺少网关地址或访问令牌，请重新执行 wctx remote add/pair")
        return f"{gw}/mcp/{rvid}", token
    finally:
        st.close()


def main(argv: list[str] | None = None) -> int:
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            enc = (getattr(_stream, "encoding", "") or "").lower().replace("_", "-")
            if enc != "utf-8":
                try:
                    _stream.reconfigure(encoding="utf-8", errors="replace")
                except Exception:
                    pass

    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.cmd == "init":
            res = init_vault(
                args.path,
                name=args.name,
                layout=args.layout,
                dry_run=args.dry_run,
                source_dir=args.source_dir,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "mount":
            res = mount_source_folder(
                args.vault,
                args.source_dir,
                mount_name=args.name,
                run_sync=not args.no_sync,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "unmount":
            res = unmount_source_folder(
                args.vault,
                args.mount_name,
                purge_mirrors=not args.keep_mirrors,
                rebuild=True,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "relink":
            res = relink_source_path(
                args.vault,
                args.new_source_dir,
                mount_name=args.mount,
                run_sync=not args.no_sync,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "sync":
            wctx_home = Path(os.environ.get("WCTX_HOME") or (Path.home() / ".wiki-context")).expanduser().resolve()
            res = sync_vault(
                args.vault,
                source=args.source,
                list_only=args.list,
                force=args.force,
                include_all_images=args.all_images,
                ocr_cmd=args.ocr_cmd,
                asr_cmd=args.asr_cmd,
                config_dir=wctx_home,
                enrich_mode=args.enrich,
                enrich_profile=args.enrich_profile,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "enrich":
            from .enrichment import process_vault_enrichment_once

            wctx_home = Path(os.environ.get("WCTX_HOME") or (Path.home() / ".wiki-context")).expanduser().resolve()
            res = process_vault_enrichment_once(
                args.vault,
                config_dir=wctx_home,
                enrich_profile=args.profile,
                drain=True,
                max_batches=args.max_batches,
                force_rebuild=not args.no_rebuild,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok", False) else 1

        if args.cmd == "index":
            if args.check:
                ok, msgs = check_index(args.vault, deep=args.deep)
                for m in msgs:
                    print(m)
                print("Index check: OK" if ok else "Index check: FAILED")
                return 0 if ok else 1
            summary = rebuild_index(args.vault, force=args.force)
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "search":
            if args.route:
                print(json.dumps(route(args.query), ensure_ascii=False, indent=2))
                return 0
            idx = BM25Index(args.vault)
            try:
                hits = idx.search(args.query, k=args.k, kind=args.kind)
                for h in hits:
                    h.pop("_q_idf", None)
                print(json.dumps(hits, ensure_ascii=False, indent=2))
                return 0
            finally:
                idx.close()

        if args.cmd == "context":
            svc = KBService(args.vault, local_memory=True)
            try:
                out = svc.tool_context({
                    "question": args.question,
                    "expanded_terms": args.expand,
                    "max_tokens": args.max_tokens,
                    "project": getattr(args, "project", "") or "",
                })
                if args.json or "error" in out:
                    print(json.dumps(out, ensure_ascii=False, indent=2))
                    return 1 if "error" in out else 0
                print(out["context_markdown"])
                return 0
            finally:
                svc.close()

        if args.cmd == "lint":
            rep = lint_vault(args.vault)
            if args.json:
                print(json.dumps(rep, ensure_ascii=False, indent=2))
            else:
                for e in rep["errors"]:
                    print(f"ERROR [{e['code']}] {e['file']}: {e['detail']}")
                for w in rep["warnings"]:
                    print(f"WARN  [{w['code']}] {w['file']}: {w['detail']}")
                print(f"Lint summary: {rep['error_count']} error(s), {rep['warning_count']} warning(s)")
            return 0 if rep["ok"] else 1

        if args.cmd == "freshness":
            if args.action == "snapshot":
                updated = snapshot_wiki_hashes(args.vault, page=args.page)
                print(json.dumps({"snapshotted_pages": updated}, ensure_ascii=False, indent=2))
                return 0
            rows = check_vault_freshness(args.vault, only_stale=args.only_stale)
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 1 if any(r["state"] in {"stale", "missing"} for r in rows) else 0

        if args.cmd == "compile":
            res = compile_vault(
                args.vault,
                model=args.model,
                base_url=args.base_url,
                protocol=args.protocol,
                max_items=args.max_items,
                workers=args.workers,
                max_tokens=args.max_tokens,
                disable_thinking=args.disable_thinking,
                project_rollup=args.project_rollup,
                skip_csv=args.skip_csv,
                overwrite_reviewed=args.overwrite_reviewed,
                dry_run=args.dry_run,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "serve":
            if args.test:
                return selftest_mcp(args.vault)
            return run_stdio_server(args.vault)

        if args.cmd == "hub":
            if args.hub_action == "serve":
                from .kb_hub import run_hub_stdio
                return run_hub_stdio(config_dir=args.config_dir)

        if args.cmd == "gateway":
            console_vmap, default_tok_file = load_console_vault_map(args.config_dir)
            vmap = parse_vault_specs(args.vault) if args.vault else console_vmap
            if not vmap:
                raise ValueError(
                    "No vaults configured. Pass `--vault id=/path/to/vault` or onboard vaults first via `wctx ui`."
                )
            if args.test:
                return selftest_gateway(vmap)
            tok_file = args.token_file or (str(default_tok_file) if default_tok_file.is_file() else None)
            reg = TokenRegistry(token_file=tok_file)
            if not reg.has_any_token:
                print(
                    "[WARNING] No active Bearer tokens found (set WCTX_TOKENS or create tokens in `wctx ui` / tokens.json); "
                    "all /mcp and /v1/* requests will return 401 Unauthorized until a token is added.",
                    file=sys.stderr,
                    flush=True,
                )
            gw_ctx = build_standalone_gateway_context(
                args.config_dir,
                token_file=tok_file,
                registry=reg,
            )
            gw = MultiVaultGateway(
                vmap,
                tokens=reg,
                telemetry=gw_ctx["telemetry"],
                instance_id=gw_ctx["instance_id"],
                fp=gw_ctx["fp"],
                on_redeem_pairing=gw_ctx["on_redeem_pairing"],
                config_dir=args.config_dir,
                watch_console_file=(not bool(args.vault)),
            )
            srv = create_http_server(gw, host=args.host, port=args.port, allow_zero_tokens=True)
            udp_resp = None
            if getattr(args, "lan_discovery", False) and gw_ctx["instance_id"] and gw_ctx["fp"]:
                udp_resp = LanDiscoveryResponder(
                    instance_id=gw_ctx["instance_id"],
                    fp=gw_ctx["fp"],
                    host_label=socket.gethostname(),
                    get_gateway_port=lambda: srv.server_address[1],
                    get_capabilities=lambda: ["context"],
                )
                udp_resp.start()
            print(
                f"wiki-context gateway listening on http://{args.host}:{args.port} "
                f"(vaults={list(vmap)}, default='{gw.default_vault_id}', "
                f"token_file={tok_file or 'env-only'})",
                flush=True,
            )
            try:
                srv.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                if udp_resp is not None:
                    udp_resp.stop()
                srv.server_close()
                gw.close()
                gw_ctx["telemetry"].close()
            return 0

        if args.cmd == "bridge":
            if args.vault:
                url, token = _resolve_remote_bridge_target(args.vault, args.config_dir)
                return run_bridge(url=args.url or url, token=args.token or token)
            return run_bridge(url=args.url, token=args.token)

        if args.cmd == "remember":
            store = MemoryStore(args.vault, scrub_fn=scrub_secrets)
            note = store.remember(
                args.text,
                kind=args.kind,
                related_sources=args.source,
                tags=args.tag,
                triggers=args.trigger,
                why=args.why,
                author=args.author,
            )
            print(json.dumps({
                "note_id": note.note_id,
                "kind": note.kind,
                "status": note.status,
                "related_sources": list(note.related_sources),
                "triggers": list(note.triggers),
                "file": str(note.file_path),
            }, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "memory":
            if args.mem_action == "serve":
                if args.test:
                    return selftest_memory_mcp()
                return run_memory_stdio_server(config_dir=args.config_dir)

            if args.mem_action == "core":
                cfg_dir = resolve_config_dir(args.config_dir)
                eng = MemoryEngine(cfg_dir / "memory", flat_layout=False, scrub_fn=scrub_secrets)
                print(eng.read_core_markdown(), end="")
                return 0

            if args.mem_action == "sync-clients":
                from .clients import CLIENT_BY_ID, inspect_all_clients, sync_client_mcp_config

                st = ConsoleState(config_dir=args.config_dir, enable_watcher=False, defer_vault_hydration=True)
                try:
                    enabled = not bool(args.disable)
                    st.set_memory_mcp_enabled(enabled)
                    desired = st.build_desired_client_servers(include_memory=enabled)
                    if args.client:
                        target_cids = [c for c in args.client if c in CLIENT_BY_ID]
                        bad = [c for c in args.client if c not in CLIENT_BY_ID]
                        if bad:
                            raise ValueError(f"Unsupported client(s): {', '.join(bad)}")
                    else:
                        target_cids = [c["id"] for c in inspect_all_clients(home=st.client_home) if c["installed"]]
                    results = [
                        sync_client_mcp_config(
                            cid,
                            desired,
                            remove_unlisted_wctx=True,
                            home=st.client_home,
                            config_dir=st.config_dir,
                        )
                        for cid in target_cids
                    ]
                    if results:
                        st.record_clients_synced()
                    print(json.dumps({"memory_mcp_enabled": enabled, "results": results}, ensure_ascii=False, indent=2))
                    return 0
                finally:
                    st.close()

            if getattr(args, "vault", None):
                vstore = MemoryStore(args.vault, scrub_fn=scrub_secrets)
                eng = vstore.engine
            else:
                cfg_dir = resolve_config_dir(getattr(args, "config_dir", None))
                eng = MemoryEngine(cfg_dir / "memory", flat_layout=False, scrub_fn=scrub_secrets)

            if args.mem_action == "save":
                proj_key = ""
                proj_path = ""
                if not eng.flat_layout:
                    proj_key, _, _ = resolve_project_key(args.project)
                    proj_path = resolve_project_local_path(args.project)
                note, meta = eng.save(
                    args.text,
                    kind=args.kind,
                    scope=args.scope,
                    project=proj_key,
                    project_path=proj_path,
                    related_sources=args.source,
                    tags=args.tag,
                    triggers=args.trigger,
                    entities=args.entity,
                    why=args.why,
                    author=args.author,
                    pinned=args.pinned,
                    expires_at=args.expires_at,
                    occurred_start=getattr(args, "occurred_start", ""),
                    occurred_end=getattr(args, "occurred_end", ""),
                    note_id=args.id,
                    supersedes=args.supersedes,
                    auto_supersede=not getattr(args, "no_auto_supersede", False),
                    rejected_options=(args.rejected_option or None),
                    session_id=getattr(args, "session_id", ""),
                )
                print(json.dumps({"saved": True, **meta, "memory": note.to_dict()}, ensure_ascii=False, indent=2))
                return 0

            if args.mem_action == "recall":
                proj_key = ""
                if not eng.flat_layout:
                    proj_key, _, _ = resolve_project_key(args.project)
                hits = eng.recall(
                    args.query,
                    scope=("vault" if eng.flat_layout else args.scope),
                    project=proj_key,
                    kind=args.kind,
                    tags=args.tag,
                    include_history=args.include_history,
                    include_dormant=getattr(args, "include_dormant", False),
                    min_score=getattr(args, "min_score", None),
                    as_of=getattr(args, "as_of", ""),
                    time_from=getattr(args, "time_from", ""),
                    time_to=getattr(args, "time_to", ""),
                    limit=args.limit,
                    record_access=False,
                )
                print(json.dumps({
                    "count": len(hits),
                    "memories": [n.to_dict(score=sc) for n, sc in hits],
                }, ensure_ascii=False, indent=2))
                return 0

            if args.mem_action == "forget":
                ok = eng.update_status(args.id, "archived", reason=args.reason)
                print(json.dumps({"archived": ok, "id": args.id}, ensure_ascii=False, indent=2))
                return 0 if ok else 1

            if args.mem_action == "list":
                proj_key = None
                if args.project:
                    pk, _, _ = resolve_project_key(args.project)
                    proj_key = pk or args.project
                st_arg = None if args.status == "all" else args.status
                sc_arg = None if args.scope == "all" else args.scope
                rows = [
                    n.to_dict()
                    for n in eng.list_notes(
                        status=st_arg,
                        scope=sc_arg,
                        project=proj_key,
                        kind=args.kind,
                        sort=getattr(args, "sort", "default"),
                    )
                ]
                print(json.dumps({"count": len(rows), "memories": rows}, ensure_ascii=False, indent=2))
                return 0

            if args.mem_action == "lint":
                rep = eng.lint_memory(
                    apply_expire=not args.no_expire,
                    dormant_days=getattr(args, "dormant_days", 90),
                    apply_project_lifecycle=not getattr(args, "no_project_lifecycle", False),
                )
                print(json.dumps(rep, ensure_ascii=False, indent=2))
                return 0

            if args.mem_action == "projects":
                pact = args.projects_action
                if pact == "list":
                    rows = eng.list_projects(dormant_days=getattr(args, "dormant_days", 90))
                    print(json.dumps({"count": len(rows), "projects": rows}, ensure_ascii=False, indent=2))
                    return 0
                target_proj = (args.project or args.target_project or "").strip()
                if not target_proj:
                    raise ValueError(f"target project or --project is required for `wctx memory projects {pact}`")
                status_map = {
                    "archive": "archived",
                    "dormant": "dormant",
                    "activate": "active",
                }
                res = eng.set_project_status(
                    target_proj,
                    status_map[pact],
                    reason=getattr(args, "reason", ""),
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0

            if args.mem_action == "import":
                raw_items = json.loads(Path(args.file).read_text(encoding="utf-8"))
                items = raw_items.get("memories", raw_items) if isinstance(raw_items, dict) else raw_items
                created = eng.import_json_items(items if isinstance(items, list) else [])
                print(json.dumps({"imported_count": len(created), "ids": created}, ensure_ascii=False, indent=2))
                return 0

            if args.mem_action == "dream":
                from .memory_dream import dream_memory

                rep = dream_memory(
                    eng,
                    model=args.model,
                    base_url=args.base_url,
                    api_key=args.api_key,
                    protocol=args.protocol or "openai",
                    config_dir=args.config_dir,
                    scope=args.scope,
                    project=args.project,
                    dry_run=args.dry_run,
                    max_notes=args.max_notes,
                    update_portrait=bool(getattr(args, "portrait", False)),
                )
                print(json.dumps(rep, ensure_ascii=False, indent=2))
                return 0

            if args.mem_action == "portrait":
                from .memory_dream import generate_portrait

                if args.generate:
                    rep = generate_portrait(
                        eng,
                        model=args.model,
                        base_url=args.base_url,
                        api_key=args.api_key,
                        protocol=args.protocol or "openai",
                        config_dir=args.config_dir,
                        dry_run=args.dry_run,
                        use_llm=not bool(args.no_llm),
                        force=bool(getattr(args, "force", False)),
                    )
                    print(json.dumps(rep, ensure_ascii=False, indent=2))
                    return 0
                pp = eng.root_dir / "PORTRAIT.md"
                if pp.is_file():
                    print(pp.read_text(encoding="utf-8", errors="replace"), end="")
                else:
                    print(json.dumps({"exists": False, "portrait_path": str(pp)}, ensure_ascii=False, indent=2))
                return 0

            if args.mem_action == "inbox":
                act = args.inbox_action
                if act == "list":
                    rows = [n.to_dict() for n in eng.list_inbox()]
                    print(json.dumps({"count": len(rows), "inbox": rows}, ensure_ascii=False, indent=2))
                    return 0
                cid = (args.id or args.target_id or "").strip()
                if not cid:
                    raise ValueError(f"--id or target_id is required for `wctx memory inbox {act}`")
                if act == "approve":
                    note, meta = eng.approve_inbox(
                        cid,
                        supersedes=getattr(args, "supersedes", ""),
                        auto_supersede=not getattr(args, "no_auto_supersede", False),
                    )
                    print(json.dumps({"approved": True, **meta, "memory": note.to_dict()}, ensure_ascii=False, indent=2))
                    return 0
                res = eng.reject_inbox(cid, reason=args.reason)
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0

            if args.mem_action == "conflicts":
                cact = args.conflicts_action
                if cact == "list":
                    rows = eng.list_conflicts(status=args.status, project=getattr(args, "project", ""))
                    print(json.dumps({"count": len(rows), "conflicts": rows}, ensure_ascii=False, indent=2))
                    return 0
                cid = (args.id or args.target_conflict or "").strip()
                if not cid:
                    raise ValueError("--id or conflict_id is required for `wctx memory conflicts resolve`")
                if not args.decision:
                    raise ValueError("--decision (replace|coexist|discard_new) is required for `wctx memory conflicts resolve`")
                res = eng.resolve_conflict(cid, args.decision, reason=getattr(args, "reason", ""))
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0

            if args.mem_action == "rebuild":
                count = eng.rebuild_index()
                print(json.dumps({"rebuilt": True, "total_indexed": count}, ensure_ascii=False, indent=2))
                return 0

            if args.mem_action == "harvest":
                from .memory_harvester import (
                    harvest_claude_transcript,
                    harvest_codex_sessions,
                    harvest_dsh_sessions,
                    harvest_git_commits,
                )

                results: list[dict[str, object]] = []
                use_llm = not bool(args.no_llm)
                max_files = max(1, int(getattr(args, "max_files", 20) or 20))
                if args.claude_transcript:
                    results.append(
                        harvest_claude_transcript(
                            args.claude_transcript,
                            config_dir=args.config_dir,
                            project=args.project,
                            use_llm=use_llm,
                            dry_run=args.dry_run,
                        )
                    )
                if args.git_repo:
                    results.append(
                        harvest_git_commits(
                            args.git_repo,
                            config_dir=args.config_dir,
                            use_llm=use_llm,
                            dry_run=args.dry_run,
                        )
                    )
                has_explicit_source = bool(args.claude_transcript or args.git_repo or args.codex_dir or args.dsh_dir)
                if args.codex_dir or not has_explicit_source:
                    results.append(
                        harvest_codex_sessions(
                            args.codex_dir or None,
                            config_dir=args.config_dir,
                            project=args.project,
                            max_files=max_files,
                            use_llm=use_llm,
                            dry_run=args.dry_run,
                        )
                    )
                default_dsh_dir = Path.home() / ".dsh" / "sessions"
                if args.dsh_dir or (not has_explicit_source and default_dsh_dir.is_dir()):
                    results.append(
                        harvest_dsh_sessions(
                            args.dsh_dir or None,
                            config_dir=args.config_dir,
                            project=args.project,
                            max_files=max_files,
                            use_llm=use_llm,
                            dry_run=args.dry_run,
                        )
                    )
                print(json.dumps({"results": results}, ensure_ascii=False, indent=2))
                return 0

        if args.cmd == "notes":
            store = MemoryStore(args.vault, scrub_fn=scrub_secrets)
            if args.action == "forget":
                if not args.id:
                    raise ValueError("--id is required for `wctx notes forget`")
                ok = store.update_status(args.id, "archived")
                print(json.dumps({"archived": ok, "note_id": args.id}, ensure_ascii=False, indent=2))
                return 0 if ok else 1
            if args.action == "import":
                if not args.file:
                    raise ValueError("--file is required for `wctx notes import`")
                raw_items = json.loads(Path(args.file).read_text(encoding="utf-8"))
                items = raw_items.get("memories", raw_items) if isinstance(raw_items, dict) else raw_items
                created = store.import_json_items(items if isinstance(items, list) else [])
                print(json.dumps({"imported_count": len(created), "note_ids": created}, ensure_ascii=False, indent=2))
                return 0
            st_filter = None if args.status == "all" else args.status
            rows = [
                {
                    "note_id": n.note_id,
                    "kind": n.kind,
                    "status": n.status,
                    "author": n.author,
                    "created_at": to_shanghai_iso(n.created_at),
                    "updated_at": to_shanghai_iso(n.updated_at or n.created_at),
                    "related_sources": list(n.related_sources),
                    "text": n.text,
                }
                for n in store.list_notes(status=st_filter)
            ]
            print(json.dumps({"vault": store.cfg.name, "count": len(rows), "notes": rows}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "synonyms":
            rep = mine_synonyms(args.vault, apply=args.apply, clean_existing=args.clean)
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "profile":
            if args.generate:
                res = generate_domain_profile(args.vault, force=args.force)
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            cfg = VaultConfig.load(args.vault)
            print(json.dumps({"vault": cfg.name, "domain_profile": load_domain_profile(args.vault)}, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "eval":
            rep = evaluate_vault(args.vault, questions_path=args.questions)
            if args.json:
                print(json.dumps(rep, ensure_ascii=False, indent=2))
            else:
                for r in rep["rows"]:
                    st = ("PASS" if r["context_ok"] else "MISS") if r["answerable"] else ("GUARD_OK" if r["guard_ok"] else "GUARD_MISS")
                    print(f"{r['id']:<16} {r['route']:<8} {st:<10} {r['elapsed_ms']:>6.2f}ms  {r['question'][:54]}")
                print("-" * 88)
                print(
                    f"Strict Recall: {rep['context_pack_hits']}/{rep['answerable_total']} ({rep['strict_recall']:.1%}) "
                    f"[Naive BM25: {rep['naive_bm25_recall']:.1%}] | MRR: {rep['mrr']:.3f} | "
                    f"Guardrail: {rep['guardrail_accuracy']:.1%} | Median: {rep['median_latency_ms']:.2f}ms | "
                    f"Composite: {rep['composite_score']}"
                )
            return 0 if (rep["strict_recall"] >= 1.0 and rep["guardrail_accuracy"] >= 1.0) else 1

        if args.cmd in {"ui", "console"}:
            extra_v = parse_vault_specs(args.vault) if args.vault else {}
            return run_console(
                host=args.host,
                port=args.port,
                config_dir=args.config_dir,
                extra_vault_specs=extra_v,
                open_browser=not args.no_browser,
                allow_remote_admin=args.allow_remote_admin,
                sidecar=args.sidecar,
                watch_stdin_eof=args.watch_stdin_eof,
            )

        if args.cmd == "doctor":
            rep = run_doctor(config_dir=args.config_dir, probe_tls=args.probe_tls)
            if args.json:
                print(json.dumps(rep, ensure_ascii=False, indent=2))
            else:
                print(f"wiki-context v{rep['version']} ({rep['platform']})")
                for chk in rep["checks"]:
                    icon = "OK  " if chk["level"] == "ok" else ("WARN" if chk["level"] == "warn" else ("ERR " if chk["level"] == "error" else "INFO"))
                    print(f"[{icon}] {chk['label']}: {chk['detail']}")
                    if chk["fix"]:
                        print(f"       -> {chk['fix']}")
                print(
                    f"Services: ui={rep['services']['ui']['detail']} | "
                    f"gateway={rep['services']['gateway']['detail']}"
                )
            return 0 if rep["python"]["ok"] else 1

        if args.cmd == "service":
            if args.action == "status":
                st = service_status(args.target)
                print(json.dumps(st, ensure_ascii=False, indent=2))
                return 0
            if args.action == "render":
                spec = render_service_definition(
                    args.target,
                    host=args.host,
                    port=args.port,
                    config_dir=args.config_dir,
                    vault_specs=args.vault,
                    token_file=args.token_file,
                    allow_remote_admin=args.allow_remote_admin,
                )
                if args.json:
                    print(json.dumps(spec, ensure_ascii=False, indent=2))
                else:
                    print(spec["content"], end="")
                return 0
            if args.action == "install":
                res = install_service(
                    args.target,
                    host=args.host,
                    port=args.port,
                    config_dir=args.config_dir,
                    vault_specs=args.vault,
                    token_file=args.token_file,
                    allow_remote_admin=args.allow_remote_admin,
                    dry_run=args.dry_run,
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            res = uninstall_service(args.target, dry_run=args.dry_run)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "remote":
            if args.action == "probe":
                rep = probe_remote_gateway(args.url or "", args.token or "")
                print(json.dumps(rep, ensure_ascii=False, indent=2))
                return 0
            st = ConsoleState(config_dir=args.config_dir)
            try:
                if args.action == "list":
                    remotes = [v for v in st.list_vaults_detailed() if v.get("kind") == "remote"]
                    print(json.dumps({"count": len(remotes), "remotes": remotes}, ensure_ascii=False, indent=2))
                    return 0
                if args.action == "pair":
                    code = (args.code or os.environ.get("WCTX_PAIR_CODE") or "").strip()
                    if not code:
                        raise ValueError("Usage: wctx remote pair <wctx1_配对码>（或设置 WCTX_PAIR_CODE）")
                    res = st.connect_with_pairing_code(
                        code=code,
                        client_label=args.label or "",
                        selected_remote_ids=args.vault or None,
                        sync_clients=not args.no_sync_clients,
                        allow_loopback=bool(args.allow_loopback),
                    )
                    print(json.dumps(res, ensure_ascii=False, indent=2))
                    return 0
                if args.action == "add":
                    res = st.connect_remote_gateway(
                        gateway_url=args.url or "",
                        token=args.token or "",
                        selected_remote_ids=args.vault or None,
                        sync_clients=not args.no_sync_clients,
                    )
                    print(json.dumps(res, ensure_ascii=False, indent=2))
                    return 0
                if not args.id:
                    raise ValueError("Please specify --id <vault_id> for `wctx remote remove`")
                ok = st.unregister_vault(args.id)
                print(json.dumps({"removed": ok, "id": args.id}, ensure_ascii=False, indent=2))
                return 0 if ok else 1
            finally:
                st.close()

        if args.cmd == "hook":
            from .agent_triggers import run_session_hook

            out_text, rc = run_session_hook(
                args.target,
                config_dir=args.config_dir,
                project=args.project,
            )
            if out_text:
                print(out_text, end="" if out_text.endswith("\n") else "\n", flush=True)
            return rc

        if args.cmd == "dingtalk":
            cfg_dir = resolve_config_dir(args.config_dir)
            dws_home_arg = Path(args.dws_home).expanduser().resolve() if getattr(args, "dws_home", None) else None

            if args.dingtalk_action == "serve":
                from .dingtalk_mcp import run_dingtalk_mcp_stdio

                return run_dingtalk_mcp_stdio(cfg_dir, dws_home=dws_home_arg)

            if args.dingtalk_action == "sync-clients":
                from .clients import sync_dingtalk_mcp_clients

                enabled = not bool(args.disable)
                results = sync_dingtalk_mcp_clients(
                    cfg_dir,
                    enable=enabled,
                    dws_home=dws_home_arg,
                )
                print(json.dumps({"enabled": enabled, "config_dir": str(cfg_dir), "dws_home": str(dws_home_arg) if dws_home_arg else "", "results": results}, ensure_ascii=False, indent=2))
                return 0

            console_file = cfg_dir / "console.json"
            cdata: dict[str, object] = {}
            if console_file.is_file():
                raw_c = json.loads(console_file.read_text(encoding="utf-8"))
                if isinstance(raw_c, dict):
                    cdata = raw_c
            dt_cfg = cdata.get("dingtalk") if isinstance(cdata.get("dingtalk"), dict) else {}
            all_vaults = [v for v in (cdata.get("vaults") or []) if isinstance(v, dict)]

            if args.dingtalk_action == "status":
                from .dws_client import DwsBinaryManager, read_auth_state

                bm = DwsBinaryManager(cfg_dir, dws_home=dws_home_arg)
                det = bm.detect()
                auth_st = read_auth_state(bm.dws_cfg_dir)
                connected = [
                    {
                        "vault_id": str(v.get("id") or ""),
                        "name": str(v.get("name") or ""),
                        "source_type": str(v.get("source_type") or ""),
                        "target_id": str(v.get("dingtalk_target_id") or ""),
                        "last_synced_at": str(v.get("dingtalk_last_synced_at") or ""),
                        "last_partial_at": str(v.get("dingtalk_last_partial_at") or ""),
                        "redaction_state": str(v.get("redaction_state") or "idle"),
                        "sensitive": bool(v.get("sensitive", False)),
                        "llm_egress": str(v.get("llm_egress") or ""),
                    }
                    for v in all_vaults
                    if v.get("source_type") in DINGTALK_SYNC_SOURCE_TYPES
                ]
                print(json.dumps({
                    "config_dir": str(cfg_dir),
                    "dws_home": str(bm.dws_home),
                    "dws_cfg_dir": str(bm.dws_cfg_dir),
                    "bin_installed": bool(det.get("installed")),
                    "bin_version": str(det.get("version") or ""),
                    "bin_path": str(det.get("bin_path") or ""),
                    "auth_state": str(auth_st.get("state") or "ACTIVE"),
                    "auth_epoch": int(auth_st.get("auth_epoch") or 0),
                    "active_profile": "" if auth_st.get("state") == "LOGGED_OUT" else str(dt_cfg.get("active_profile") or ""),
                    "connected_vaults": connected,
                }, ensure_ascii=False, indent=2))
                return 0

            if args.dingtalk_action == "digest":
                from .dingtalk_digest import generate_dingtalk_digests

                target_arg = str(args.vault or "").strip()
                vpath_dig: Path | None = None
                cand_path = Path(target_arg).expanduser()
                if cand_path.is_dir() and (cand_path / "vault.json").is_file():
                    vpath_dig = cand_path.resolve()
                else:
                    matched = next((v for v in all_vaults if str(v.get("id") or "") == target_arg), None)
                    if matched is None:
                        raise ValueError(f"Vault '{target_arg}' not found in {console_file}")
                    raw_p = str(matched.get("path") or "").strip()
                    if not raw_p:
                        raise ValueError(f"Vault '{target_arg}' has no configured path")
                    vpath_dig = Path(raw_p).expanduser().resolve()
                rep_dig = generate_dingtalk_digests(
                    vpath_dig,
                    period=args.period,
                    min_messages=args.min_messages,
                    config_dir=cfg_dir,
                    dry_run=bool(args.dry_run),
                )
                print(json.dumps(rep_dig, ensure_ascii=False, indent=2))
                return 0

            if args.dingtalk_action == "sync":
                from .dingtalk_chat_sync import sync_dingtalk_chat_to_vault
                from .dingtalk_sync import sync_dingtalk_minutes_to_vault, sync_dingtalk_wiki_to_vault
                from .dws_client import DwsBinaryManager, DwsReadOnlyRunner, read_auth_state
                from .state_lock import atomic_write_json, file_lock

                bm = DwsBinaryManager(cfg_dir, dws_home=dws_home_arg)
                runner = DwsReadOnlyRunner(bm)
                auth_st = read_auth_state(bm.dws_cfg_dir)
                if str(auth_st.get("state") or "ACTIVE") == "LOGGED_OUT":
                    raise PermissionError("DingTalk is logged out (LOGGED_OUT); please log in before syncing")
                revoked = {str(p).strip() for p in (auth_st.get("revoked_profiles") or []) if str(p).strip()}

                if args.all:
                    targets = [v for v in all_vaults if v.get("source_type") in DINGTALK_SYNC_SOURCE_TYPES]
                else:
                    vid_req = str(args.vault or "").strip()
                    matched_v = next((v for v in all_vaults if str(v.get("id") or "") == vid_req), None)
                    if matched_v is None:
                        raise ValueError(f"Vault '{vid_req}' not found in {console_file}")
                    if matched_v.get("source_type") not in DINGTALK_SYNC_SOURCE_TYPES:
                        raise ValueError(f"Vault '{vid_req}' is not a DingTalk sync vault (source_type={matched_v.get('source_type')})")
                    targets = [matched_v]

                results_sync: list[dict[str, object]] = []
                any_failed = False
                for rec in targets:
                    vid = str(rec.get("id") or "").strip()
                    stype = str(rec.get("source_type") or "").strip()
                    raw_p = str(rec.get("path") or "").strip()
                    vdir = Path(raw_p).expanduser().resolve()
                    vcfg = VaultConfig.load(vdir, strict=True)
                    if vcfg.redaction_state in {"pending", "failed"}:
                        any_failed = True
                        results_sync.append({
                            "vault_id": vid,
                            "source_type": stype,
                            "status": "FAILED",
                            "ok": False,
                            "error": f"redaction_state={vcfg.redaction_state}",
                        })
                        continue
                    prof = str(rec.get("dingtalk_profile") or dt_cfg.get("active_profile") or "").strip()
                    if not prof or prof in revoked:
                        any_failed = True
                        results_sync.append({
                            "vault_id": vid,
                            "source_type": stype,
                            "status": "FAILED",
                            "ok": False,
                            "error": "No valid non-revoked DingTalk profile configured",
                        })
                        continue
                    dt_priv = is_private_vault(vcfg, vault_id=vid, config_dir=cfg_dir)
                    exp_epoch = int(vcfg.redaction_epoch)
                    dt_filter = rec.get("dingtalk_filter") if isinstance(rec.get("dingtalk_filter"), dict) else {}
                    if stype == "dingtalk_wiki":
                        rep_dt = sync_dingtalk_wiki_to_vault(
                            runner,
                            profile=prof,
                            workspace_id=str(rec.get("dingtalk_target_id") or ""),
                            workspace_name=str(rec.get("name") or vid),
                            vault_dir=vdir,
                            config_dir=cfg_dir,
                            force=bool(args.force),
                            sensitive=dt_priv,
                            expected_redaction_epoch=exp_epoch,
                        )
                    elif stype == "dingtalk_minutes":
                        rep_dt = sync_dingtalk_minutes_to_vault(
                            runner,
                            profile=prof,
                            scope=str(dt_filter.get("scope") or "all"),
                            days=int(dt_filter.get("days") if dt_filter.get("days") is not None else 90),
                            tag_id=str(dt_filter.get("tag_id") or ""),
                            vault_name=str(rec.get("name") or vid),
                            vault_dir=vdir,
                            config_dir=cfg_dir,
                            force=bool(args.force),
                            sensitive=dt_priv,
                            expected_redaction_epoch=exp_epoch,
                        )
                    else:
                        scope_mode = str(dt_filter.get("chat_scope_mode") or "allowlist")
                        conv_ids = list(dt_filter.get("conversation_ids") or ())
                        if not conv_ids and scope_mode == "allowlist":
                            raw_tid = str(rec.get("dingtalk_target_id") or "")
                            if raw_tid.startswith("allowlist:"):
                                conv_ids = [x.strip() for x in raw_tid[len("allowlist:"):].split(",") if x.strip()]
                        rep_dt = sync_dingtalk_chat_to_vault(
                            runner,
                            profile=prof,
                            vault_dir=vdir,
                            chat_scope_mode=scope_mode,
                            conversation_ids=conv_ids,
                            vault_name=str(rec.get("name") or vid),
                            config_dir=cfg_dir,
                            force=bool(args.force),
                            sensitive=dt_priv,
                            expected_redaction_epoch=exp_epoch,
                        )
                    if rep_dt.get("index_report") is None and not rep_dt.get("aborted"):
                        rep_dt["index_report"] = sync_vault(vdir, config_dir=cfg_dir, rebuild=True)

                    dt_st = str(rep_dt.get("status") or "").upper()
                    if rep_dt.get("aborted") or dt_st == "FAILED":
                        any_failed = True
                    if console_file.is_file() and not rep_dt.get("aborted"):
                        synced_at = str(rep_dt.get("synced_at") or "")
                        with file_lock(cfg_dir / ".state.lock", blocking=True):
                            live_doc = json.loads(console_file.read_text(encoding="utf-8"))
                            if isinstance(live_doc, dict):
                                changed = False
                                for lv in live_doc.get("vaults") or []:
                                    if isinstance(lv, dict) and str(lv.get("id") or "") == vid:
                                        if synced_at and dt_st == "SUCCEEDED":
                                            lv["dingtalk_last_synced_at"] = synced_at
                                            changed = True
                                        elif synced_at and dt_st == "PARTIAL_SAVED":
                                            lv["dingtalk_last_partial_at"] = synced_at
                                            changed = True
                                        if rep_dt.get("dm_skipped_count") is not None:
                                            lv["dingtalk_dm_skipped_count"] = max(0, int(rep_dt["dm_skipped_count"]))
                                            changed = True
                                        if rep_dt.get("fetch_mode"):
                                            lv["dingtalk_fetch_mode"] = str(rep_dt["fetch_mode"])
                                            changed = True
                                        break
                                if changed:
                                    atomic_write_json(console_file, live_doc)
                    results_sync.append({"vault_id": vid, **rep_dt})
                print(json.dumps({
                    "ok": not any_failed,
                    "config_dir": str(cfg_dir),
                    "dws_home": str(bm.dws_home),
                    "results": results_sync,
                }, ensure_ascii=False, indent=2))
                return 1 if any_failed else 0

        if args.cmd == "rp-export":
            from .axure_render import export_rp_visuals

            rep_rp = export_rp_visuals(
                args.input,
                args.output,
                fmt=args.format,
                page_idx=args.page,
            )
            print(json.dumps(rep_rp, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "admin":
            cfg_base = args.config_dir or os.environ.get("WCTX_HOME") or (Path.home() / ".wiki-context")
            store = AdminAuthStore(Path(cfg_base))
            store.ensure_initialized()
            if args.action == "status":
                info = store.get_status()
                if args.json:
                    print(json.dumps(info, ensure_ascii=False, indent=2))
                else:
                    flag = "待首次修改" if info["must_change_password"] else "已设置自定义密码"
                    updated = info["password_updated_at"] or "尚未修改"
                    print(f"管理员账号：{info['username']}（状态：{flag}，最近修改：{updated}）")
                return 0
            if args.action == "reset-password":
                info = store.reset_to_default()
                if args.json:
                    print(json.dumps({"ok": True, **info}, ensure_ascii=False, indent=2))
                else:
                    print("已重置 Web 控制台管理员账号为 root / 1234（所有旧登录会话已失效，首次登录须修改密码）。")
                return 0
            if args.action == "set-password":
                import getpass

                new_pwd = args.password
                if new_pwd is None:
                    new_pwd = getpass.getpass("请输入新密码（至少 6 位，不可为 1234）：")
                    cfm_pwd = getpass.getpass("请再次输入新密码：")
                    if new_pwd != cfm_pwd:
                        print("两次输入的密码不一致。", file=sys.stderr)
                        return 1
                info = store.set_password_admin(
                    new_pwd,
                    username=args.username,
                    must_change=False,
                )
                if args.json:
                    print(json.dumps({"ok": True, **info}, ensure_ascii=False, indent=2))
                else:
                    print(f"已更新管理员 {info['username']} 的密码（所有旧登录会话已失效）。")
                return 0

    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
