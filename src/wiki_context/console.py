"""wiki-context Control Console & Embedded Multi-Vault Gateway (`wctx ui` / `wctx console`).

Provides a zero-dependency local Web Control Plane for:
1. Onboarding folders into four-layer `wiki-context` vaults + importing external folders;
2. Issuing SHA-256 Bearer tokens and configuring vault-level + directory-prefix RBAC (`acl`);
3. One-click MCP plugin configuration for DSH, Codex CLI, Claude Code, WorkBuddy, Cursor, and Antigravity;
4. Viewing, creating, editing, archiving, and importing Layer-4 Operational Memory & Errata notes;
5. Simultaneously serving live `/mcp`, `/mcp/<vault_id>`, `/v1/*`, and `/healthz` Gateway routes.
"""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import hashlib
import hmac
import html as _html
import ipaddress
import json
import mimetypes
import os
import random
import re
import secrets
import select
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlparse

from . import __version__
from .admin_auth import AdminAuthStore, LoginRateLimiter
from .assistant import (
    AssistantCancelled,
    AssistantSessionManager,
    CancelToken,
    DEFAULT_PLAIN_READ_TIMEOUT,
    DEFAULT_STREAM_READ_TIMEOUT,
    DEFAULT_TOTAL_TIMEOUT,
    ToolSupportCache,
    _build_cancellable_opener,
    _cancel_error_payload,
    _extract_visual_candidates,
    _markdown_to_doc_ir_blocks,
    agent_answer,
    answer as assistant_answer,
    deep_research_answer,
    generate_research_plan,
    probe_anthropic_tool_support,
    probe_openai_tool_support,
)
from .report_export import build_docx_report, build_markdown_report
from .web_import import import_raw_content_to_vault, import_urls_to_vault
from .assistant_tools import (
    AgentToolExecutor,
    EvidencePool,
    KB_READ_LINES_MAX_CHARS,
    truncate_read_lines,
    truncate_read_outline,
    validate_sensitive_pool_selection,
)
from .conversation_store import ConversationStore
from .clients import (
    CLIENT_BY_ID,
    disconnect_client_mcp_config,
    discover_vaults_from_clients,
    inspect_all_clients,
    preview_client_mcp_diff,
    remove_vault_from_configured_clients,
    render_client_snippet,
    resolve_wctx_command,
    sync_client_mcp_config,
)
from .config import (
    VALID_LLM_EGRESS,
    VaultConfig,
    assert_vault_llm_allowed,
    is_private_vault,
    normalize_domain_profile,
    save_domain_profile,
)
from .compiler import (
    LLM_PROVIDER_PRESETS,
    compile_vault,
    generate_domain_profile,
    is_local_llm_url,
    plan_compilation,
    should_refresh_domain_profile,
    test_llm_connection,
)
from .context import AllowAllPolicy, PrefixACLPolicy, Principal, SynonymBook
from .updater import WebUpdateManager, build_restart_argv
from .discovery import (
    LanDiscoveryResponder,
    PairingManager,
    compute_host_fingerprint,
    decode_pairing_code,
    discover_tailscale_peers,
    probe_lan_udp,
    probe_verified_pairing_endpoint,
)
from .gateway import (
    DEFAULT_FILE_TOKEN_SCOPES,
    GatewayRoutesMixin,
    MultiVaultGateway,
    TokenRegistry,
    _HighBacklogHTTPServer,
    create_http_server,
    is_loopback_ip,
    is_token_expired,
    normalize_client_ip,
    normalize_expires_at,
    normalize_ip_policy,
    normalize_ip_rule,
    RESTRICTED_EGRESS,
    normalize_llm_egress_policy,
    normalize_token_scopes,
    resolve_effective_llm_egress,
    resolve_vault_llm_egress,
)
from .dingtalk_sync import (
    SYNC_STATE_FILENAME as DINGTALK_SYNC_STATE_FILENAME,
    _extract_list_and_completeness as _extract_dws_list_strict,
    _strip_inline_html_wrappers,
    sync_dingtalk_minutes_to_vault,
    sync_dingtalk_wiki_to_vault,
)
from .dingtalk_chat_sync import (
    WAL_DB_FILENAME as DINGTALK_WAL_DB_FILENAME,
    list_dingtalk_groups as _list_dingtalk_groups_impl,
    redact_vault_dingtalk_files,
    sync_dingtalk_chat_to_vault,
)
from .dws_client import (
    DingTalkLoginManager,
    DwsBinaryManager,
    DwsError,
    DwsReadOnlyRunner,
    DwsWriteBlockedError,
    _parse_profiles_payload,
    compute_needs_profile_pick,
    is_remote_client as _is_remote_dws_client,
    read_auth_state,
)
from .freshness import snapshot_wiki_hashes
from .ima_sync import ImaClient, ImaOpenApiError, _mask_secret, sync_ima_kb_to_vault
from .nas_sync import (
    NAS_SYNC_STATE_FILENAME,
    NasSyncError,
    _normalize_remote_nas_path,
    create_nas_client,
    normalize_nas_url,
    sync_nas_to_vault,
)
from .svn_sync import (
    SVN_SYNC_STATE_FILENAME,
    SvnDavClient,
    SvnSyncError,
    _normalize_subpath as _normalize_svn_subpath,
    normalize_svn_url,
    sync_svn_to_vault,
)
from .feishu_sync import (
    FEISHU_SYNC_STATE_FILENAME,
    FeishuClient,
    FeishuSyncError,
    _mask_app_id,
    normalize_feishu_domain,
    parse_feishu_wiki_token,
    poll_feishu_app_registration,
    poll_feishu_device_token,
    start_feishu_app_registration,
    start_feishu_device_authorization,
    sync_feishu_to_vault,
)
from .qr_svg import render_qr_svg_data_uri

DINGTALK_SYNC_SOURCE_TYPES = frozenset({"dingtalk_wiki", "dingtalk_minutes", "dingtalk_chat"})
READONLY_SYNC_SOURCE_TYPES = frozenset({"ima", "nas", "svn", "feishu"}) | DINGTALK_SYNC_SOURCE_TYPES
_EGRESS_PREC: dict[str, int] = {"": 0, "allow": 0, "only_local": 2, "forbid": 3}
_PRIVACY_ACTIVE_REDACTION_STATES = frozenset({"pending", "failed"})


class ConflictError(RuntimeError):
    """HTTP 409 conflict error with structured machine-readable ``code``."""

    def __init__(self, message: str, *, code: str = "CONFLICT") -> None:
        super().__init__(message)
        self.code = code


class _RedactionBusyError(ConflictError):
    """Raised before destructive redaction steps when jobs or locks time out."""

    def __init__(self, message: str, *, code: str = "REDACTION_IN_PROGRESS") -> None:
        super().__init__(message, code=code)


def _normalize_chat_scope_filter(dt_filter: dict[str, Any] | None) -> tuple[str, list[str], str]:
    """Validate and canonicalize ``dingtalk_chat`` filter into ``(mode, sorted_ids, target_id)``."""
    raw = dict(dt_filter or {})
    conv_type_hint = str(raw.get("conversation_type") or raw.get("conversationType") or "").strip().lower()
    if conv_type_hint and conv_type_hint != "group":
        raise ValueError("钉钉群聊知识库仅支持群聊（group），禁止接入私聊/单聊")
    mode = str(raw.get("chat_scope_mode") or "allowlist").strip().lower()
    if mode not in {"allowlist", "all_groups"}:
        raise ValueError("chat_scope_mode 仅支持 allowlist 或 all_groups")
    raw_ids = raw.get("conversation_ids")
    if mode == "all_groups":
        return "all_groups", [], "all_groups"
    if not isinstance(raw_ids, (list, tuple, set)):
        raise ValueError("allowlist 模式必须提供 conversation_ids 群 ID 列表")
    conv_ids = sorted({str(cid).strip() for cid in raw_ids if str(cid).strip()})
    if not conv_ids:
        raise ValueError("请至少选择一个要同步的钉钉群聊")
    return "allowlist", conv_ids, f"allowlist:{','.join(conv_ids)}"


def _normalize_chat_lookback_days(raw: Any, *, default: int = 7) -> int:
    """Validate DingTalk group-chat lookback window in days (1..365)."""
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        raise ValueError("群聊回溯天数需在 1-365 之间")
    try:
        days = int(raw)
    except (TypeError, ValueError):
        raise ValueError("群聊回溯天数需在 1-365 之间")
    if days < 1 or days > 365:
        raise ValueError("群聊回溯天数需在 1-365 之间")
    return days


def _extract_dt_error_meta(dt_res: dict[str, Any] | None) -> tuple[str, str, bool, str]:
    """Extract ``(error_category, error_reason, retryable, error_text)`` from a sync report."""
    if not isinstance(dt_res, dict):
        return "", "", False, ""
    err_cat = str(dt_res.get("error_category") or "").strip()
    err_reason = str(dt_res.get("error_reason") or "").strip()
    has_retryable = "retryable" in dt_res
    err_retryable = bool(dt_res.get("retryable")) if has_retryable else False
    err_text = str(dt_res.get("error") or "").strip()
    errs = dt_res.get("errors")
    if isinstance(errs, list) and errs:
        first = errs[0]
        if isinstance(first, dict):
            if not err_cat:
                err_cat = str(first.get("category") or first.get("error_category") or "").strip()
            if not err_reason:
                err_reason = str(first.get("reason") or first.get("error_reason") or "").strip()
            if not has_retryable and "retryable" in first:
                err_retryable = bool(first.get("retryable"))
            if not err_text:
                err_text = str(first.get("error") or first.get("message") or "").strip()
        elif not err_text:
            err_text = str(first).strip()
    if not err_reason and dt_res.get("reason"):
        err_reason = str(dt_res.get("reason") or "").strip()
    if not err_text and dt_res.get("status"):
        err_text = f"同步状态：{dt_res.get('status')}"
    if not has_retryable and not err_retryable:
        err_retryable = str(dt_res.get("status") or "").upper() in {"PARTIAL_SAVED", "PARTIAL_STALE", "FAILED"} and err_cat != "auth"
    return err_cat, err_reason, err_retryable, err_text


def _read_wal_fetch_mode_ro(vault_dir: Path) -> str:
    """Read ``fetch_mode`` from `.dingtalk_wal.sqlite` in strict read-only mode without creating sidecars."""
    db_path = vault_dir / DINGTALK_WAL_DB_FILENAME
    if not db_path.is_file() or db_path.is_symlink():
        return ""
    try:
        uri = f"file:{quote(str(db_path.resolve()))}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            row = con.execute(
                "SELECT fetch_mode FROM cursors ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
            return str(row[0] or "") if row else ""
        finally:
            con.close()
    except sqlite3.Error:
        return ""


def _read_wal_has_scope_ro(vault_dir: Path, scope_key: str) -> bool:
    """Check whether `.dingtalk_wal.sqlite` already tracks ``scope_key`` (strict read-only)."""
    db_path = vault_dir / DINGTALK_WAL_DB_FILENAME
    if not db_path.is_file() or db_path.is_symlink():
        return False
    try:
        uri = f"file:{quote(str(db_path.resolve()))}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            row = con.execute(
                "SELECT 1 FROM cursors WHERE scope_key = ? LIMIT 1",
                (scope_key,),
            ).fetchone()
            return bool(row)
        finally:
            con.close()
    except sqlite3.Error:
        return False


def _quarantine_wiki_dir(vdir: Path, wiki_root: Path, epoch: int) -> list[str]:
    """Physically move pre-redaction ``wiki/`` (incl. ``wiki/digests/``) to `.quarantine/pre_redaction_e<N>/`."""
    moved: list[str] = []
    if not wiki_root.is_dir() or wiki_root.is_symlink():
        wiki_root.mkdir(parents=True, exist_ok=True)
        return moved
    wiki_resolved = wiki_root.resolve()
    q_dir = vdir / ".quarantine" / f"pre_redaction_e{int(epoch)}" / "wiki"
    for child in sorted(wiki_root.iterdir(), key=lambda p: p.name):
        if child.is_symlink():
            continue
        try:
            child_res = child.resolve()
            child_res.relative_to(wiki_resolved)
        except (ValueError, OSError):
            continue
        q_dir.mkdir(parents=True, exist_ok=True)
        dest = q_dir / child.name
        if dest.exists():
            if dest.is_dir() and not dest.is_symlink():
                shutil.rmtree(dest)
            else:
                dest.unlink(missing_ok=True)
        shutil.move(str(child_res), str(dest))
        moved.append(child.name)
    wiki_root.mkdir(parents=True, exist_ok=True)
    return moved


def _clear_mirrors_for_redaction(
    mirrors_root: Path,
    *,
    preserve_dir: Path | None = None,
    preserve_names: frozenset[str] = frozenset({".sync.lock"}),
) -> None:
    """Remove pre-redaction mirrors and ``mirrors/.previous/`` safely without removing ``index_root``, `.sync.lock`, or following symlinks."""
    if not mirrors_root.is_dir() or mirrors_root.is_symlink():
        return
    m_resolved = mirrors_root.resolve()
    p_resolved = preserve_dir.resolve() if preserve_dir is not None else None
    for child in list(mirrors_root.iterdir()):
        if child.is_symlink():
            continue
        if child.name in preserve_names:
            continue
        try:
            c_res = child.resolve()
            c_res.relative_to(m_resolved)
        except (ValueError, OSError):
            continue
        if p_resolved is not None and (c_res == p_resolved or c_res in p_resolved.parents):
            continue
        if c_res.is_dir():
            shutil.rmtree(c_res)
        else:
            c_res.unlink(missing_ok=True)


def _purge_all_index_generations(index_root: Path, *, keep_gen: str = "") -> list[str]:
    """Delete all ``gen-*`` directories (bypassing ``KEEP_GENERATIONS=2``), recording locked dirs in `.trash.json`."""
    if not index_root.is_dir():
        return []
    trash_file = index_root / ".trash.json"
    deferred: set[str] = set()
    if trash_file.is_file():
        try:
            raw_list = json.loads(trash_file.read_text(encoding="utf-8"))
            if isinstance(raw_list, list):
                for name in raw_list:
                    if isinstance(name, str) and name and "/" not in name and ".." not in name:
                        deferred.add(name)
        except (OSError, ValueError):
            pass

    for child in list(index_root.iterdir()):
        if not child.is_dir() or not child.name.startswith("gen-") or child.name == keep_gen:
            continue
        try:
            shutil.rmtree(child)
            deferred.discard(child.name)
        except OSError:
            deferred.add(child.name)

    for name in list(deferred):
        if name == keep_gen:
            deferred.discard(name)
            continue
        gpath = index_root / name
        if not gpath.exists():
            deferred.discard(name)
            continue
        try:
            shutil.rmtree(gpath)
            deferred.discard(name)
        except OSError:
            pass

    if deferred:
        atomic_write_text(trash_file, json.dumps(sorted(deferred), indent=2) + "\n")
    elif trash_file.is_file():
        try:
            trash_file.unlink(missing_ok=True)
        except OSError:
            pass
    return sorted(deferred)


def _read_trash_list(index_root: Path) -> list[str]:
    trash_file = index_root / ".trash.json"
    if not trash_file.is_file():
        return []
    try:
        raw = json.loads(trash_file.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return [str(x) for x in raw if isinstance(x, str) and x.strip()]
    except (OSError, ValueError):
        pass
    return []


def _read_active_generation_id(index_root: Path) -> str:
    cur_file = index_root / "current.json"
    if not cur_file.is_file():
        return ""
    try:
        raw = json.loads(cur_file.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return str(raw.get("generation_id") or "").strip()
    except (OSError, ValueError):
        pass
    return ""


def _read_vault_json_strict(vdir: Path) -> tuple[Path, dict[str, Any]]:
    """Read authoritative ``vault.json`` (or ``.vault.json``) strictly (fail-closed)."""
    for fname in ("vault.json", ".vault.json"):
        cand = vdir / fname
        if cand.is_file() and not cand.is_symlink():
            raw = json.loads(cand.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError(f"Vault config '{cand}' must contain a JSON object")
            return cand, raw
    raise FileNotFoundError(f"Vault config not found in '{vdir}'")
DINGTALK_AUTO_SYNC_INTERVALS: dict[str, int] = {
    "off": 0,
    "1h": 3600,
    "1d": 86400,
    "1w": 7 * 86400,
    "1m": 30 * 86400,
}
DEFAULT_DINGTALK_AUTO_SYNC_INTERVAL = "1d"


def normalize_dingtalk_sync_interval(
    raw: Any,
    *,
    default: str = DEFAULT_DINGTALK_AUTO_SYNC_INTERVAL,
    strict: bool = False,
) -> str:
    text = str(raw or "").strip().lower()
    if not text:
        if strict:
            raise ValueError("不支持的定时周期，仅支持 off / 1h / 1d / 1w / 1m")
        return default
    if text in DINGTALK_AUTO_SYNC_INTERVALS:
        return text
    if strict:
        raise ValueError(f"不支持的定时周期：{text}（仅支持 off / 1h / 1d / 1w / 1m）")
    return default


def _parse_iso_timestamp(raw: Any) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        from datetime import datetime, timezone

        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _format_epoch_iso_shanghai(epoch_ts: float) -> str:
    from datetime import datetime, timedelta, timezone

    return datetime.fromtimestamp(epoch_ts, tz=timezone(timedelta(hours=8))).isoformat(timespec="seconds")


def compute_due_dingtalk_vaults(
    vaults: list[dict[str, Any]],
    *,
    interval: str,
    now_ts: float | None = None,
    backoff_until_map: dict[str, float] | None = None,
    schedule_anchor_ts: float | None = None,
) -> tuple[list[dict[str, Any]], float | None]:
    """Return due DingTalk vaults (oldest-synced first) and earliest next-run epoch."""
    norm = normalize_dingtalk_sync_interval(interval, default=DEFAULT_DINGTALK_AUTO_SYNC_INTERVAL)
    if norm == "off":
        return [], None
    interval_sec = DINGTALK_AUTO_SYNC_INTERVALS[norm]
    now = time.time() if now_ts is None else float(now_ts)
    backoff = backoff_until_map or {}

    due_items: list[tuple[float, dict[str, Any]]] = []
    earliest_next: float | None = None

    for v in vaults:
        if not isinstance(v, dict):
            continue
        if str(v.get("source_type") or "") not in DINGTALK_SYNC_SOURCE_TYPES:
            continue
        vid = str(v.get("id") or "").strip()
        if not vid:
            continue
        ref_ts = _parse_iso_timestamp(v.get("dingtalk_last_synced_at"))
        if ref_ts is None:
            ref_ts = _parse_iso_timestamp(v.get("added_at"))
        if schedule_anchor_ts is not None:
            eff_ref = max(ref_ts, schedule_anchor_ts) if ref_ts is not None else schedule_anchor_ts
        else:
            eff_ref = ref_ts
        base_due = (eff_ref + interval_sec) if eff_ref is not None else now
        eff_due = max(base_due, float(backoff.get(vid, 0.0)))
        if earliest_next is None or eff_due < earliest_next:
            earliest_next = eff_due
        if eff_due <= now:
            sort_key = ref_ts if ref_ts is not None else 0.0
            due_items.append((sort_key, v))

    due_items.sort(key=lambda pair: (pair[0], str(pair[1].get("id") or "")))
    return [item for _, item in due_items], earliest_next
from .lint import lint_vault
from .indexer import compute_vault_storage_bytes, rebuild_index
from .mcp_server import _is_catalog_ref, scrub_secrets
from .net import (
    _is_private_or_cgnat_ip,
    _parse_ip_unwrapped,
    build_safe_opener,
    describe_trust_store,
    is_local_llm_url as _net_is_local_llm_url,
    is_private_or_local_llm_url,
    resolve_and_pin_host,
    resolve_llm_api_key,
    validate_llm_base_url,
    validate_service_base_url,
)
from .policy import effective_mirror_max_bytes
from .memory import (
    MemoryEngine,
    MemoryNote,
    MemoryStore,
    is_project_private,
    load_privacy_policy,
    resolve_project_key,
    resolve_project_local_path,
)
from .memory_dream import (
    draft_memory_fields,
    dream_memory,
    enrich_memory_note,
    generate_portrait,
    read_portrait_summary,
    url_origin,
)
from .ops import detect_stale_mcp_processes, run_doctor
from .axure_render import (
    _safe_filename as _rp_safe_filename,
    extract_rp_visual_ir,
    inspect_rp_file,
    render_rp_html,
    render_rp_page_cached,
    render_rp_page_svg,
    render_rp_page_svg_by_index,
)
from .office_preview import inspect_office_file, render_office_preview
from .ooxml_builder import build_docx, build_pptx, build_xlsx
from .ooxml_patch import FormulaProtectionError, OOXMLPatchEngine, PatchTargetNotFoundError
from .scaffold import (
    create_managed_vault,
    import_external_folder,
    init_vault,
    inspect_folder,
    mount_source_folder,
    onboard_folder,
    relink_source_path,
    unmount_source_folder,
)
from .search import IndexUnavailableError, is_excluded_source, route as route_query
from .state_lock import (
    atomic_write_json,
    atomic_write_text,
    clear_daemon_info,
    ensure_schema_version,
    file_lock,
    probe_live_daemon,
    resolve_external_tool,
    write_daemon_info,
)
from .remote_client import RemoteVaultClient, RemoteVaultRef
from .enrichment import ENRICH_LOCK_FILENAME, EnrichmentQueue, EnrichmentScheduler
from .sync import HttpVLMProvider, _sync_vault_locked, detect_unsynced_sources, sync_vault
from .telemetry import TelemetryStore, is_telemetry_enabled
from .time_utils import SHANGHAI_TZ, iso_shanghai, parse_iso_epoch, slug_shanghai, to_shanghai_iso
from .ui_assets import render_console_html
from .watcher import VaultWatcherManager
from .workspace import (
    SessionWorkspaceManager,
    WorkspaceConflictError,
    WorkspaceSecurityError,
    ZipBombError,
    _validate_aid,
    _validate_ws_id,
)


def _now_iso() -> str:
    return iso_shanghai()


_GEN_ID_TS_RE = re.compile(r"^gen-(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(?:-|$)")


def _timestamp_from_generation_id(gen_id: str) -> str:
    """Extract a Shanghai ISO-8601 timestamp from ``gen-YYYYMMDDTHHMMSS-...``."""
    raw = str(gen_id or "").strip()
    m = _GEN_ID_TS_RE.match(raw)
    if not m:
        return ""
    try:
        parsed = dt.datetime(
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4)),
            int(m.group(5)),
            int(m.group(6)),
            tzinfo=SHANGHAI_TZ,
        )
    except ValueError:
        return ""
    return iso_shanghai(parsed)


def _resolve_vault_created_at(item: dict[str, Any], vpath: Path | None = None) -> str:
    """Resolve normalized Shanghai creation timestamp from registry, vault.json, or directory stat."""
    raw = str(item.get("created_at") or item.get("added_at") or "").strip()
    if raw:
        return to_shanghai_iso(raw)
    if vpath is not None:
        for cfg_name in ("vault.json", ".vault.json"):
            cfg_file = vpath / cfg_name
            try:
                if cfg_file.is_file():
                    loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        c_raw = str(loaded.get("created_at") or "").strip()
                        if c_raw:
                            return to_shanghai_iso(c_raw)
            except (OSError, ValueError):
                pass
        try:
            st = vpath.stat()
            birthtime = getattr(st, "st_birthtime", None)
            if isinstance(birthtime, (int, float)) and birthtime > 0:
                ts = float(birthtime)
            else:
                positives = [float(t) for t in (st.st_ctime, st.st_mtime) if t and t > 0]
                ts = min(positives) if positives else 0.0
            if ts > 0:
                return iso_shanghai(dt.datetime.fromtimestamp(ts, tz=SHANGHAI_TZ))
        except OSError:
            pass
    return ""


def _resolve_vault_updated_at(*candidates: Any) -> str:
    """Return the latest valid timestamp among candidates, normalized to Shanghai ISO-8601."""
    best_raw = ""
    best_epoch = 0.0
    for cand in candidates:
        raw = str(cand or "").strip()
        if not raw:
            continue
        epoch = parse_iso_epoch(raw)
        if epoch > best_epoch:
            best_epoch = epoch
            best_raw = raw
    return to_shanghai_iso(best_raw) if best_raw else ""


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _slugify_vault_id(name: str, existing: set[str]) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip().lower()).strip("-")
    if not s:
        s = "wiki"
    elif not s.startswith("wiki"):
        s = f"wiki-{s}"
    cand = s
    idx = 2
    while cand in existing:
        cand = f"{s}-{idx}"
        idx += 1
    return cand


def _is_loopback_host(host: str) -> bool:
    h = host.strip().lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _mask_token(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    if len(s) > 12:
        return f"{s[:7]}…{s[-4:]}"
    return "••••••"


def normalize_gateway_url(raw_url: str) -> str:
    """Normalize user-entered gateway address (e.g. `192.168.1.25:8090` or `http://host:8090/mcp/wiki`) to base URL."""
    s = (raw_url or "").strip()
    if not s:
        raise ValueError("请填写远程知识库网关地址（例如 http://192.168.1.25:8090）")
    if not s.startswith(("http://", "https://")):
        s = f"http://{s}"
    parsed = urlparse(s)
    if not parsed.netloc:
        raise ValueError(f"远程网关地址格式不正确: {raw_url}")
    clean_path = (parsed.path or "").rstrip("/")
    if clean_path == "/mcp":
        clean_path = ""
    elif "/mcp/" in clean_path:
        clean_path = clean_path.split("/mcp/", 1)[0]
    elif clean_path.endswith("/healthz"):
        clean_path = clean_path[: -len("/healthz")]
    return f"{parsed.scheme}://{parsed.netloc}{clean_path}".rstrip("/")


_LAN_IPS_CACHE_LOCK = threading.Lock()
_LAN_IPS_CACHE: tuple[float, list[dict[str, str]]] | None = None
_LAN_IPS_CACHE_TTL_SEC = 15.0

MAX_EXPORT_REPORT_BYTES = 16 * 1024 * 1024

_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_SKIP_IFACE_PREFIXES = (
    "lo",
    "docker",
    "br-",
    "veth",
    "virbr",
    "cni",
    "flannel",
    "kube",
    "podman",
    "vmnet",
    "vboxnet",
    "awdl",
    "llw",
    "anpi",
    "bridge",
    "gif",
    "stf",
)
_IP_KIND_LABELS = {"lan": "局域网", "tailscale": "Tailscale", "public": "公网", "other": "本机"}
_IP_KIND_ORDER = {"lan": 0, "tailscale": 1, "public": 2, "other": 3}


def is_unusable_share_ip(ip_str: str) -> bool:
    """Return True if `ip_str` should not be offered as a shareable IPv4 endpoint."""
    try:
        addr = ipaddress.ip_address((ip_str or "").strip())
    except ValueError:
        return True
    if addr.version != 4:
        return True
    return bool(
        addr.is_loopback
        or addr.is_link_local
        or addr.is_unspecified
        or addr.is_multicast
        or addr.is_reserved
        or addr in _FAKE_IP_NET
    )


def classify_host_ip(ip_str: str, iface: str = "") -> str:
    """Classify a host IPv4 address into `'lan'`, `'tailscale'`, `'public'`, or `'other'`."""
    addr = ipaddress.ip_address((ip_str or "").strip())
    if addr.version != 4:
        return "other"
    if addr in _CGNAT_NET or iface.lower().startswith(("tailscale", "ts")):
        return "tailscale"
    if addr.is_private:
        return "lan"
    if addr.is_global:
        return "public"
    return "other"


def _should_skip_iface(iface: str) -> bool:
    low = (iface or "").strip().lower()
    return bool(low) and low.startswith(_SKIP_IFACE_PREFIXES)


def _parse_ifconfig_ipv4(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    cur_iface = ""
    cur_up = True
    for raw_line in (text or "").splitlines():
        if raw_line and not raw_line[0].isspace():
            hdr_match = re.match(r"^([A-Za-z0-9_.:-]+):\s+flags=\d+<([^>]*)>", raw_line)
            if hdr_match:
                cur_iface = hdr_match.group(1)
                flags = {f.strip().upper() for f in hdr_match.group(2).split(",")}
                cur_up = "UP" in flags
            else:
                cur_iface = raw_line.split(":", 1)[0].strip()
                cur_up = True
            continue
        if not cur_iface or not cur_up or _should_skip_iface(cur_iface):
            continue
        m = re.search(r"\binet\s+(\d{1,3}(?:\.\d{1,3}){3})\b", raw_line)
        if m:
            out.append((cur_iface, m.group(1)))
    return out


def _parse_ip_addr_ipv4(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for raw_line in (text or "").splitlines():
        m = re.match(r"^\d+:\s+([^\s:@]+)(?:@[^\s:]+)?\s+inet\s+(\d{1,3}(?:\.\d{1,3}){3})(?:/\d+)?\b", raw_line.strip())
        if not m:
            continue
        iface, ip = m.group(1), m.group(2)
        if _should_skip_iface(iface):
            continue
        out.append((iface, ip))
    return out


def _enumerate_interface_ipv4() -> list[tuple[str, str]]:
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["ifconfig"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                return _parse_ifconfig_ipv4(proc.stdout)
        except (OSError, subprocess.SubprocessError):
            pass
    elif sys.platform.startswith("linux"):
        try:
            proc = subprocess.run(
                ["ip", "-4", "-o", "addr", "show", "up"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                return _parse_ip_addr_ipv4(proc.stdout)
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            proc = subprocess.run(
                ["ifconfig"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                return _parse_ifconfig_ipv4(proc.stdout)
        except (OSError, subprocess.SubprocessError):
            pass
    elif os.name == "nt":
        try:
            infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
            return [("", str(info[4][0])) for info in infos if info and len(info) >= 5 and info[4]]
        except OSError:
            pass
    return []


def detect_host_ip_entries(*, force_refresh: bool = False) -> list[dict[str, str]]:
    """Detect all usable non-loopback IPv4 addresses (LAN, Tailscale, Public), excluding proxy fake-IPs."""
    global _LAN_IPS_CACHE
    now = time.monotonic()
    if not force_refresh:
        with _LAN_IPS_CACHE_LOCK:
            if _LAN_IPS_CACHE is not None and (now - _LAN_IPS_CACHE[0]) < _LAN_IPS_CACHE_TTL_SEC:
                return [dict(item) for item in _LAN_IPS_CACHE[1]]

    seen_ips: dict[str, dict[str, str]] = {}

    def _add(ip: str, iface: str = "") -> None:
        clean_ip = (ip or "").strip()
        if not clean_ip or is_unusable_share_ip(clean_ip):
            return
        kind = classify_host_ip(clean_ip, iface)
        if clean_ip in seen_ips:
            if iface and not seen_ips[clean_ip]["iface"]:
                seen_ips[clean_ip]["iface"] = iface
            return
        seen_ips[clean_ip] = {
            "ip": clean_ip,
            "kind": kind,
            "label": _IP_KIND_LABELS.get(kind, "本机"),
            "iface": iface,
        }

    for iface, ip in _enumerate_interface_ipv4():
        _add(ip, iface)

    for probe_target in (("10.255.255.255", 1), ("1.1.1.1", 80)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(probe_target)
                _add(s.getsockname()[0])
        except OSError:
            pass

    if not any(item["kind"] == "tailscale" for item in seen_ips.values()):
        try:
            ts = discover_tailscale_peers()
            for tip in ts.get("self_ips") or []:
                _add(str(tip), "tailscale")
        except Exception:
            pass

    if not seen_ips:
        try:
            _, _, ips = socket.gethostbyname_ex(socket.gethostname())
            for ip in ips:
                _add(ip)
        except OSError:
            pass

    entries = sorted(
        seen_ips.values(),
        key=lambda item: _IP_KIND_ORDER.get(item["kind"], 99),
    )

    with _LAN_IPS_CACHE_LOCK:
        _LAN_IPS_CACHE = (now, [dict(item) for item in entries])
    return entries


def detect_lan_ips(*, force_refresh: bool = False) -> list[str]:
    """Best-effort zero-dependency detection of usable non-loopback IPv4 addresses."""
    return [e["ip"] for e in detect_host_ip_entries(force_refresh=force_refresh)]


class RemoteGatewayError(ValueError):
    """Raised when a remote gateway HTTP call returns an explicit error status."""

    def __init__(self, message: str, *, status_code: int = 0) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class _StateTx:
    """In-memory transaction state passed to ``ConsoleState._mutate_state`` callbacks."""

    console: dict[str, Any]
    remotes: dict[str, Any] | None = None
    tokens: dict[str, Any] | None = None
    save_console: bool = True
    save_remotes: bool = False
    save_tokens: bool = False


def _enable_vault_in_tx(
    tx: _StateTx,
    vid: str,
    *,
    base_url: str,
    model: str,
) -> None:
    """Auto-enable a vault in ``assistant.enabled_vaults`` inside ``_mutate_state``."""
    asst = dict(tx.console.get("assistant")) if isinstance(tx.console.get("assistant"), dict) else {}
    ev = dict(asst.get("enabled_vaults")) if isinstance(asst.get("enabled_vaults"), dict) else {}
    if vid not in ev or not isinstance(ev.get(vid), dict):
        ev[vid] = {
            "base_url": base_url,
            "model": model,
            "enabled_at": _now_iso(),
        }
        asst["enabled_vaults"] = ev
        asst.setdefault("disabled", False)
        tx.console["assistant"] = asst


def _is_undeclared_confirmed(
    conf_map: dict[str, Any],
    vault_id: str,
    *,
    gateway_url: str,
    remote_vault_id: str,
    base_url: str,
    model: str,
) -> bool:
    rec = conf_map.get(vault_id)
    if not isinstance(rec, dict):
        return False
    return (
        str(rec.get("gateway_url") or "").strip().rstrip("/") == gateway_url.strip().rstrip("/")
        and str(rec.get("remote_vault_id") or "").strip() == remote_vault_id.strip()
        and str(rec.get("base_url") or "").strip().rstrip("/") == base_url.strip().rstrip("/")
        and str(rec.get("model") or "").strip() == model.strip()
    )


def _collect_local_errata_for_source(svc: Any, source: str) -> list[dict[str, str]]:
    src_norm = str(source or "").strip().replace("\\", "/")
    if not src_norm:
        return []
    mstore = getattr(getattr(svc, "context_engine", None), "memory_store", None)
    if mstore is None:
        return []
    try:
        notes = mstore.list_notes(status="active")
    except Exception:
        return []
    pins: list[dict[str, str]] = []
    for n in notes:
        if getattr(n, "kind", "") != "errata":
            continue
        rel = [str(r).strip().replace("\\", "/") for r in (getattr(n, "related_sources", ()) or ())]
        if src_norm in rel:
            nid = str(getattr(n, "note_id", "") or "").strip()
            txt = str(getattr(n, "text", "") or "").strip()
            if nid or txt:
                pins.append({"note_id": nid, "text": txt})
    return pins


_TEXT_SOURCE_EXTS = frozenset({
    ".txt", ".log", ".csv", ".tsv", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".xml", ".html", ".htm", ".py", ".ts", ".tsx", ".js", ".jsx", ".rs", ".go", ".java",
    ".c", ".cpp", ".h", ".sh", ".sql", ".css", ".rst", ".tex",
})
_MARKDOWN_SOURCE_EXTS = frozenset({".md", ".markdown", ".mdx"})
_IMAGE_SOURCE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"})
_OFFICE_SOURCE_EXTS = frozenset({".docx", ".pptx", ".potx", ".xlsx", ".xls", ".doc", ".ppt"})
_SOURCE_MIME_MAP: dict[str, str] = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".md": "text/markdown; charset=utf-8",
    ".markdown": "text/markdown; charset=utf-8",
    ".mdx": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".tsv": "text/tab-separated-values; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
}
_MIRROR_PAGE_HDR_RE = re.compile(r"^##\s+Page\s+(\d+)\b", re.IGNORECASE)
_HEADING_PAGE_RE = re.compile(r"\bPage\s+(\d+)\b", re.IGNORECASE)
_PDFINFO_PAGES_RE = re.compile(r"^Pages:\s*(\d+)", re.MULTILINE)
_FULL_READ_MAX_LINES = 4000
_FULL_READ_MAX_BYTES = 512 * 1024
_WINDOW_READ_MAX_BYTES = 256 * 1024
_PDF_PAGE_CACHE_MAX_ENTRIES = 24
_MAX_RENDERED_PDF_PNG_BYTES = 20 * 1024 * 1024


def _classify_source_file_kind(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".pdf":
        return "pdf"
    if ext in _IMAGE_SOURCE_EXTS:
        return "image"
    if ext in _MARKDOWN_SOURCE_EXTS:
        return "markdown"
    if ext in _TEXT_SOURCE_EXTS:
        return "text"
    if ext in _OFFICE_SOURCE_EXTS:
        return "office"
    if ext == ".rp":
        return "axure"
    return "other"


def _guess_source_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _SOURCE_MIME_MAP:
        return _SOURCE_MIME_MAP[ext]
    if ext in _TEXT_SOURCE_EXTS:
        return "text/plain; charset=utf-8"
    guessed, _enc = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _infer_pdf_page_from_mirror(
    mirror_path: Path | None,
    line_start: int | None,
    heading: str = "",
) -> int | None:
    if mirror_path is not None and mirror_path.is_file() and line_start is not None and int(line_start) >= 1:
        try:
            raw_lines = mirror_path.read_text(encoding="utf-8", errors="replace").splitlines()
            hi = min(len(raw_lines), int(line_start))
            for idx in range(hi - 1, -1, -1):
                m = _MIRROR_PAGE_HDR_RE.match(raw_lines[idx].strip())
                if m:
                    return max(0, int(m.group(1)) - 1)
        except OSError:
            pass
    if heading:
        hm = _HEADING_PAGE_RE.search(heading)
        if hm:
            return max(0, int(hm.group(1)) - 1)
    return None


def _get_pdf_page_count(snap: Any, norm_src: str, pdf_path: Path) -> int | None:
    meta = getattr(snap, "docs_by_source", {}).get(norm_src) or {}
    raw_cnt = meta.get("page_count")
    if isinstance(raw_cnt, int) and raw_cnt > 0:
        return raw_cnt
    plist = getattr(snap, "pages_by_source", {}).get(norm_src) or []
    if plist:
        return len(plist)
    pdfinfo = resolve_external_tool("pdfinfo")
    if pdfinfo and pdf_path.is_file():
        try:
            proc = subprocess.run(
                [pdfinfo, str(pdf_path)],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if proc.returncode == 0:
                m = _PDFINFO_PAGES_RE.search(proc.stdout or "")
                if m:
                    cnt = int(m.group(1))
                    if cnt > 0:
                        return cnt
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    return None


def _http_json_request_cancellable(
    url: str,
    *,
    method: str = "GET",
    token: str = "",
    payload: dict[str, Any] | None = None,
    connect_timeout: float = 3.0,
    read_timeout: float = 12.0,
    cancel_token: CancelToken,
) -> Any:
    if cancel_token.is_cancelled:
        raise AssistantCancelled("请求已取消")
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data_bytes: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    try:
        validate_service_base_url(url, allow_hosts_env="", allow_insecure_http=True)
        _host, pinned_ip, _port = resolve_and_pin_host(url)
    except ValueError as exc:
        raise RemoteGatewayError(f"远程网关地址被安全策略拒绝：{exc}", status_code=400) from None
    pinned_addr = _parse_ip_unwrapped(pinned_ip)
    disable_proxy = bool(pinned_addr is not None and _is_private_or_cgnat_ip(pinned_addr))
    opener = _build_cancellable_opener(
        cancel_token,
        connect_timeout=connect_timeout,
        pinned_ip=pinned_ip,
        disable_proxy=disable_proxy,
    )
    try:
        with opener.open(req, timeout=read_timeout) as resp:
            if cancel_token.is_cancelled:
                raise AssistantCancelled("请求已取消")
            raw = resp.read().decode("utf-8", errors="replace").strip()
            return json.loads(raw) if raw else {}
    except AssistantCancelled:
        raise
    except urllib.error.HTTPError as exc:
        if cancel_token.is_cancelled:
            exc.close()
            raise AssistantCancelled("请求已取消") from None
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        finally:
            exc.close()
        detail = ""
        if err_body:
            try:
                detail = str(json.loads(err_body).get("error") or "")
            except ValueError:
                detail = err_body[:120]
        if exc.code == 401:
            raise RemoteGatewayError("远程网关鉴权失败（HTTP 401）：令牌无效、为空或已被吊销", status_code=401) from None
        if exc.code == 403:
            raise RemoteGatewayError(f"远程网关拒绝访问（HTTP 403）：{detail or '该令牌无目标知识库权限'}", status_code=403) from None
        if exc.code == 404:
            raise RemoteGatewayError(f"远程网关接口不存在（HTTP 404）：请确认地址指向 wiki-context 网关 ({url})", status_code=404) from None
        raise RemoteGatewayError(f"远程网关返回 HTTP {exc.code}：{detail or exc.reason}", status_code=exc.code) from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        if cancel_token.is_cancelled:
            raise AssistantCancelled("请求已取消") from None
        reason = getattr(exc, "reason", exc)
        raise RemoteGatewayError(
            f"无法连接到远程地址 {url}（{reason}）。请确认提供方电脑已开启局域网共享网关且防火墙放行。",
            status_code=502,
        ) from None


def _resolve_effective_visual_target_url(rt: dict[str, Any]) -> str:
    """Resolve the URL that will actually receive rendered images (VLM bypass vs main vision model)."""
    eff_vlm = str(rt.get("effective_vlm_base_url") or "").strip().rstrip("/")
    main_base = str(rt.get("base_url") or "").strip().rstrip("/")
    supports_vision = bool(rt.get("supports_vision", False))
    vlm_ready = bool(rt.get("vlm_ready", False))
    if not supports_vision and vlm_ready:
        return eff_vlm
    return main_base or eff_vlm


def _fetch_remote_vaults_cancellable(
    gateway_url: str,
    token: str,
    *,
    cancel_token: CancelToken,
    timeout: float = 4.0,
) -> dict[str, dict[str, Any]]:
    """Lightweight live GET /v1/vaults preflight that bypasses cache and aborts immediately on cancel."""
    base = normalize_gateway_url(gateway_url)
    clean_tok = (token or "").strip()
    if not clean_tok:
        raise RemoteGatewayError("缺少远端知识库访问令牌", status_code=401)
    v_resp = _http_json_request_cancellable(
        f"{base}/v1/vaults",
        method="GET",
        token=clean_tok,
        connect_timeout=min(3.0, float(timeout)),
        read_timeout=float(timeout),
        cancel_token=cancel_token,
    )
    out: dict[str, dict[str, Any]] = {}
    for v in (v_resp.get("vaults") or []) if isinstance(v_resp, dict) else []:
        if not isinstance(v, dict):
            continue
        rvid = str(v.get("id") or "").strip()
        if not rvid:
            continue
        is_sens = bool(v.get("sensitive") is True)
        raw_v_egress = str(v.get("vault_llm_egress") or v.get("llm_egress") or "").strip()
        raw_egress = str(v.get("llm_egress") or "").strip()
        eff_egress = resolve_effective_llm_egress(raw_egress, vault_sensitive=is_sens)
        dp_raw = v.get("domain_profile")
        dp = dict(dp_raw) if isinstance(dp_raw, dict) else {}
        out[rvid] = {
            "remote_vault_id": rvid,
            "name": str(v.get("name") or rvid),
            "layout": str(v.get("layout") or "en"),
            "docs": int(v.get("docs") or 0),
            "sections": int(v.get("sections") or 0),
            "sensitive": is_sens,
            "vault_llm_egress": raw_v_egress or ("only_local" if is_sens else "undeclared"),
            "llm_egress": eff_egress,
            "domain_profile": dp,
            "supports_search": bool(v.get("supports_search") is True),
            "supports_visual": bool(v.get("supports_visual") is True),
        }
    return out


def _http_json_request(
    url: str,
    *,
    method: str = "GET",
    token: str = "",
    payload: dict[str, Any] | None = None,
    timeout: float = 4.0,
) -> Any:
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data_bytes: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    try:
        validate_service_base_url(url, allow_hosts_env="", allow_insecure_http=True)
        opener, _pinned_ip = build_safe_opener(url)
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            return json.loads(raw) if raw else {}
    except ValueError as exc:
        raise ValueError(f"远程网关地址被安全策略拒绝：{exc}") from None
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        finally:
            exc.close()
        detail = ""
        if err_body:
            try:
                detail = str(json.loads(err_body).get("error") or "")
            except ValueError:
                detail = err_body[:120]
        if exc.code == 401:
            raise ValueError("远程网关鉴权失败（HTTP 401）：令牌无效、为空或已被吊销") from None
        if exc.code == 403:
            raise ValueError(f"远程网关拒绝访问（HTTP 403）：{detail or '该令牌无目标知识库权限'}") from None
        if exc.code == 404:
            raise ValueError(f"远程网关接口不存在（HTTP 404）：请确认地址指向 wiki-context 网关 ({url})") from None
        raise ValueError(f"远程网关返回 HTTP {exc.code}：{detail or exc.reason}") from None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ValueError(
            f"无法连接到远程地址 {url}（{reason}）。请确认提供方电脑已开启局域网共享网关且防火墙放行。"
        ) from None


def probe_remote_gateway(gateway_url: str, token: str, *, timeout: float = 4.0) -> dict[str, Any]:
    """Authenticate against a remote `wiki-context` gateway and discover authorized vaults."""
    base = normalize_gateway_url(gateway_url)
    clean_tok = (token or "").strip()
    if not clean_tok:
        raise ValueError("请填写远程网关签发的访问令牌 (Bearer Token)")

    who = _http_json_request(f"{base}/v1/whoami", token=clean_tok, timeout=timeout)
    v_resp = _http_json_request(f"{base}/v1/vaults", token=clean_tok, timeout=timeout)
    health_vaults: dict[str, Any] = {}
    try:
        hz = _http_json_request(f"{base}/healthz", token=clean_tok, timeout=min(timeout, 2.5))
        if isinstance(hz, dict) and isinstance(hz.get("vaults"), dict):
            health_vaults = hz["vaults"]
    except Exception:
        pass

    discovered: list[dict[str, Any]] = []
    for v in v_resp.get("vaults") or []:
        if not isinstance(v, dict):
            continue
        rvid = str(v.get("id") or "").strip()
        if not rvid:
            continue
        hz_info = health_vaults.get(rvid) if isinstance(health_vaults.get(rvid), dict) else {}
        is_sens = bool(v.get("sensitive") is True)
        eff_egress = resolve_effective_llm_egress(str(v.get("llm_egress") or "").strip(), vault_sensitive=is_sens)
        dp_raw = v.get("domain_profile")
        dp = dict(dp_raw) if isinstance(dp_raw, dict) else {}
        gen_id = str(v.get("generation_id") or hz_info.get("generation_id") or "")
        gen_at = to_shanghai_iso(str(v.get("generated_at") or hz_info.get("generated_at") or "")) or _timestamp_from_generation_id(gen_id)
        discovered.append({
            "remote_vault_id": rvid,
            "name": str(v.get("name") or rvid),
            "layout": str(v.get("layout") or "en"),
            "docs": int(v.get("docs") if v.get("docs") is not None else (hz_info.get("docs") or 0)),
            "source_bytes": int(v.get("source_bytes") if v.get("source_bytes") is not None else (hz_info.get("source_bytes") or 0)),
            "workspace_bytes": int(v.get("workspace_bytes") if v.get("workspace_bytes") is not None else (hz_info.get("workspace_bytes") or 0)),
            "sections": int(v.get("sections") if v.get("sections") is not None else (hz_info.get("sections") or 0)),
            "generation_id": gen_id,
            "generated_at": gen_at,
            "mcp_url": f"{base}/mcp/{rvid}",
            "sensitive": is_sens,
            "vault_llm_egress": str(v.get("vault_llm_egress") or v.get("llm_egress") or "").strip() or ("only_local" if is_sens else "undeclared"),
            "llm_egress": eff_egress,
            "domain_profile": dp,
            "supports_search": bool(v.get("supports_search") is True),
            "supports_visual": bool(v.get("supports_visual") is True),
        })

    return {
        "gateway_url": base,
        "uid": str(who.get("uid") or ""),
        "groups": [str(g) for g in (who.get("groups") or [])],
        "allowed_vaults": [str(x) for x in (who.get("allowed_vaults") or [])],
        "default_vault": str(v_resp.get("default") or ""),
        "vaults": discovered,
    }


def _atomic_write_json(path: Path, data: Any, *, private_mode: bool = False) -> None:
    atomic_write_json(path, data, private_mode=private_mode)


def _vault_capabilities(kind: str) -> dict[str, bool | str]:
    if kind == "remote":
        return {
            "kind": "remote",
            "can_xray": False,
            "can_shadow_diff": False,
            "can_edit_synonyms": False,
            "can_edit_memory": False,
            "can_sync": False,
            "can_watch": False,
            "can_rename": True,
        }
    return {
        "kind": "local",
        "can_xray": True,
        "can_shadow_diff": True,
        "can_edit_synonyms": True,
        "can_edit_memory": True,
        "can_sync": True,
        "can_watch": True,
        "can_rename": True,
    }


def load_console_vault_map(config_dir: Path | str | None = None) -> tuple[dict[str, Path], Path]:
    """Read registered LOCAL vaults & default tokens file path from `~/.wiki-context` (or `config_dir`)."""
    base = config_dir or os.environ.get("WCTX_HOME") or (Path.home() / ".wiki-context")
    cfg_dir = Path(base).expanduser().resolve()
    console_file = cfg_dir / "console.json"
    tokens_file = cfg_dir / "tokens.json"
    vmap: dict[str, Path] = {}
    if console_file.is_file():
        try:
            data = json.loads(console_file.read_text(encoding="utf-8"))
            for item in data.get("vaults") or []:
                if not isinstance(item, dict) or item.get("kind") == "remote":
                    continue
                vid = str(item.get("id") or "").strip()
                raw_p = str(item.get("path") or "").strip()
                if not vid or not raw_p:
                    continue
                vpath = Path(raw_p).expanduser().resolve()
                if vpath.is_dir():
                    vmap[vid] = vpath
        except (OSError, ValueError):
            pass
    return vmap, tokens_file


TOKEN_SECRETS_FILENAME = "token_secrets.json"


def _load_token_secrets(config_dir: Path) -> dict[str, str]:
    """Read the private ``token_secrets.json`` map ``{token_id: raw_secret}`` (callers hold the state lock)."""
    p = config_dir / TOKEN_SECRETS_FILENAME
    if not p.is_file():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    raw = d.get("secrets") if isinstance(d, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if isinstance(v, str) and v}


def _write_token_secret_locked(config_dir: Path, token_id: str, raw_secret: str | None) -> None:
    """Set (or drop when ``raw_secret`` is None) one token's raw secret; callers hold the state lock.

    Raw secrets live outside ``tokens.json`` (which keeps SHA-256 only) in a 0600 file so the
    console can offer one-click copy of issued keys without leaking them into token listings.
    """
    secrets_map = _load_token_secrets(config_dir)
    if raw_secret is None:
        if token_id not in secrets_map:
            return
        secrets_map.pop(token_id, None)
    else:
        secrets_map[token_id] = raw_secret
    _atomic_write_json(
        config_dir / TOKEN_SECRETS_FILENAME,
        {"version": 1, "secrets": secrets_map},
        private_mode=True,
    )


RESERVED_TOKEN_GROUPS = frozenset({"admin"})


def _normalize_token_groups(groups: list[str] | None, *, strict: bool = False) -> list[str]:
    """Normalize token user groups under the single-group model.

    - `strict=True` (writes): reject retired `admin`, `*`, and multiple distinct groups.
    - `strict=False` (tolerant reads of legacy rows): drop `admin`/`*`, prefer `all`, else first group or `reader`.
    """
    if groups is None:
        return ["reader"]
    raw: list[str] = []
    for g in groups:
        name = str(g or "").strip()
        if not name or name in raw:
            continue
        raw.append(name)
    if strict:
        if any(name in RESERVED_TOKEN_GROUPS for name in raw):
            raise ValueError("用户组 admin 已停用，请改用 all（全部知识库）、reader 或自定义用户组")
        if "*" in raw:
            raise ValueError("用户组名称不能为 *")
        if len(raw) > 1:
            raise ValueError("每个令牌只能属于一个用户组")
        return raw or ["reader"]
    filtered = [name for name in raw if name not in RESERVED_TOKEN_GROUPS and name != "*"]
    if "all" in filtered:
        return ["all"]
    return [filtered[0]] if filtered else ["reader"]


def normalize_group_vaults(raw: Any, *, strict: bool = False) -> dict[str, list[str]]:
    """Clean persisted group->allowed_vaults map. `all` and `reader` are built-in and never stored."""
    out: dict[str, list[str]] = {}
    if raw is None:
        return out
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("自定义用户组配置格式无效")
        return out
    for g, vals in raw.items():
        name = str(g or "").strip()
        if strict:
            if not name:
                raise ValueError("自定义用户组名称不能为空")
            if name in RESERVED_TOKEN_GROUPS or name in {"all", "reader", "*"}:
                raise ValueError(f"内置用户组 {name} 不可作为自定义用户组：all 固定全部库，reader 可自由调整，admin 已停用")
            if not isinstance(vals, list):
                raise ValueError(f"用户组 {name} 的知识库列表格式无效")
        elif not name or name in RESERVED_TOKEN_GROUPS or name in {"all", "reader", "*"} or not isinstance(vals, list):
            continue
        cleaned: list[str] = []
        for v in vals:
            vs = str(v or "").strip()
            if not vs:
                continue
            if vs == "*":
                cleaned = ["*"]
                break
            if vs not in cleaned:
                cleaned.append(vs)
        if not cleaned:
            if strict:
                raise ValueError(f"用户组 {name} 至少需要指定一个可访问的知识库")
            continue
        out[name] = cleaned
    return out


def resolve_groups_and_vaults(
    groups: list[str] | None,
    allowed_vaults: list[str] | None,
    *,
    group_vaults: dict[str, list[str]] | None = None,
    force_sync: bool = False,
    strict: bool = True,
) -> tuple[list[str], list[str]]:
    """Resolve (groups, allowed_vaults) under single-group semantics.

    - `all` locks vaults to `["*"]`.
    - Custom groups present in `group_vaults` own their vault scope; an explicit mismatched
      `allowed_vaults` raises unless `force_sync=True`.
    - Only `reader` (and unregistered legacy groups) may carry a custom `allowed_vaults`.
    - `allowed_vaults=None` defaults to `["*"]`; an explicit `[]` is preserved for non-KB tokens.
    """
    grp = _normalize_token_groups(groups, strict=strict)[0]
    cfg = normalize_group_vaults(group_vaults, strict=False)
    av_specified = allowed_vaults is not None
    if av_specified:
        av_raw = [str(v).strip() for v in allowed_vaults if str(v).strip()]
        av_clean = ["*"] if "*" in av_raw else list(dict.fromkeys(av_raw))
    else:
        av_clean = []

    if grp == "all":
        if av_specified and av_clean != ["*"] and not force_sync:
            raise ValueError("all 用户组固定可访问全部知识库，不能单独指定知识库；如需限制范围请选择 reader 或自定义用户组")
        return ["all"], ["*"]

    if grp in cfg:
        locked = list(cfg[grp])
        if av_specified and set(av_clean) != set(locked) and not force_sync:
            raise ValueError(f"用户组 {grp} 的知识库范围由用户组固定，不可单独修改")
        return [grp], locked

    if not av_specified:
        return [grp], ["*"]
    return [grp], av_clean


def _union_group_vaults(cfg: dict[str, list[str]], names: list[str]) -> list[str]:
    out: list[str] = []
    for g in names:
        for v in cfg.get(g) or []:
            if v == "*":
                return ["*"]
            if v not in out:
                out.append(v)
    return out


def _mint_token_into_file(
    tok_path: Path,
    lock_path: Path,
    *,
    uid: str,
    label: str = "",
    groups: list[str] | None = None,
    allowed_vaults: list[str] | None = None,
    expires_at: str = "",
    llm_egress_policy: str = "",
    scopes: list[str] | None = None,
) -> dict[str, Any]:
    """Atomically append a new SHA-256-hashed Bearer token to ``tokens.json`` under file lock."""
    uid_clean = re.sub(r"[^\w\u4e00-\u9fff.@:-]+", "-", uid.strip()).strip("-")
    if not uid_clean:
        raise ValueError("令牌身份标识 (uid) 不能为空")
    exp_norm = normalize_expires_at(expires_at)
    egress_norm = normalize_llm_egress_policy(llm_egress_policy)
    scopes_norm = list(normalize_token_scopes(scopes, default=DEFAULT_FILE_TOKEN_SCOPES))
    needs_vaults = any(sc == "kb:context" for sc in scopes_norm)

    raw_secret = f"wctx_{secrets.token_urlsafe(24)}"
    tok_id = f"tok_{secrets.token_hex(5)}"
    preview = f"{raw_secret[:9]}…{raw_secret[-4:]}"
    record: dict[str, Any] = {
        "id": tok_id,
        "label": (label or uid_clean).strip()[:80],
        "uid": uid_clean,
        "token_sha256": _sha256_hex(raw_secret),
        "token_preview": preview,
        "groups": ["reader"],
        "allowed_vaults": ["*"],
        "disabled": False,
        "created_at": _now_iso(),
    }
    if scopes is not None:
        record["scopes"] = scopes_norm
    if exp_norm:
        record["expires_at"] = exp_norm
    if egress_norm:
        record["llm_egress_policy"] = egress_norm

    tok_path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(lock_path, blocking=True):
        doc: dict[str, Any] = {"version": 2, "host_secret": "", "tokens": [], "acl": {}}
        if tok_path.is_file():
            try:
                loaded = json.loads(tok_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    doc = loaded
                    if not isinstance(doc.get("tokens"), list):
                        doc["tokens"] = []
                    if not isinstance(doc.get("acl"), dict):
                        doc["acl"] = {}
            except (OSError, ValueError):
                pass
        for i, r in enumerate(doc["tokens"]):
            if isinstance(r, dict) and not r.get("id"):
                r["id"] = f"tok_legacy_{i}"
        grp_cfg = normalize_group_vaults(doc.get("group_vaults"))
        grp_clean, av_resolved = resolve_groups_and_vaults(
            groups,
            allowed_vaults,
            group_vaults=grp_cfg,
            force_sync=False,
            strict=True,
        )
        if not av_resolved and needs_vaults:
            raise ValueError("至少需要指定一个授权知识库")
        record["groups"] = grp_clean
        record["allowed_vaults"] = av_resolved
        doc["tokens"].append(record)
        _atomic_write_json(tok_path, doc, private_mode=True)
        _write_token_secret_locked(tok_path.parent, tok_id, raw_secret)

    return {
        "token": raw_secret,
        "record": {k: v for k, v in record.items() if k != "token_sha256"},
    }


def _resolve_bound_pairing_token_locked(
    cfg_dir: Path,
    tok_path: Path,
    token_id: str,
    *,
    expected_sha256: str = "",
) -> tuple[str, dict[str, Any]]:
    """Validate and resolve a bound token's raw secret under state lock (never mints a duplicate)."""
    clean_tid = str(token_id or "").strip()
    if not clean_tid:
        raise ValueError("绑定的令牌 ID 不能为空")
    if not tok_path.is_file():
        raise ValueError("绑定的令牌已被删除，无法完成配对")
    try:
        tdata = json.loads(tok_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取令牌配置：{exc}") from exc
    rows = tdata.get("tokens") if isinstance(tdata, dict) else None
    if not isinstance(rows, list):
        raise ValueError("绑定的令牌已被删除，无法完成配对")

    matched: dict[str, Any] | None = None
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        rid = str(row.get("id") or f"tok_{i}")
        if rid == clean_tid:
            matched = dict(row)
            matched["id"] = rid
            break
    if matched is None:
        raise ValueError("绑定的令牌已被删除，无法完成配对")
    if matched.get("disabled"):
        raise ValueError("绑定的令牌已被禁用，无法完成配对")
    if is_token_expired(matched.get("expires_at")):
        raise ValueError("绑定的令牌已过期，无法完成配对")

    cur_sha = str(matched.get("token_sha256") or "").strip()
    exp_sha = str(expected_sha256 or "").strip()
    if exp_sha and (not cur_sha or not hmac.compare_digest(cur_sha, exp_sha)):
        raise ValueError("绑定的令牌密钥已变更，请重新生成配对码")

    secrets_map = _load_token_secrets(cfg_dir)
    raw_secret = secrets_map.get(clean_tid) or str(matched.get("token") or "").strip()
    if not raw_secret:
        raise ValueError("绑定的令牌未保存密钥原文，请先重置密钥或新建令牌")
    if cur_sha:
        raw_sha = hashlib.sha256(raw_secret.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(raw_sha, cur_sha):
            raise ValueError("绑定的令牌未保存密钥原文，请先重置密钥或新建令牌")

    pub_rec = {k: v for k, v in matched.items() if k not in {"token", "token_sha256"}}
    return raw_secret, pub_rec


def _is_remote_disconnected(rec: dict[str, Any]) -> bool:
    return isinstance(rec, dict) and rec.get("kind") == "remote" and bool(rec.get("disconnected"))


def _is_remote_access_revoked(rec: dict[str, Any]) -> bool:
    return (
        isinstance(rec, dict)
        and rec.get("kind") == "remote"
        and not bool(rec.get("disconnected"))
        and bool(rec.get("access_revoked"))
    )


def _is_remote_inactive(rec: dict[str, Any]) -> bool:
    return _is_remote_disconnected(rec) or _is_remote_access_revoked(rec)


def reconcile_remote_gateways_in_config(
    config_dir: Path | str,
    *,
    pre_probed: dict[tuple[str, str], tuple[dict[str, Any] | None, str]] | None = None,
    timeout: float = 3.0,
    assistant_runtime: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Probe registered remote gateways and auto-mount newly authorized vaults atomically.

    Never deletes existing local entries when a gateway is unreachable/errored, never resurrects
    vaults recorded in `ignored_remote_vaults`, and never resurrects a disconnected gateway.
    """
    cfg_dir = Path(config_dir).expanduser().resolve()
    console_file = cfg_dir / "console.json"
    remotes_file = cfg_dir / "remotes.json"
    lock_file = cfg_dir / ".state.lock"
    if not console_file.is_file():
        return {"added": [], "updated": [], "revoked": [], "restored": [], "probed": {}}

    try:
        init_cdata = json.loads(console_file.read_text(encoding="utf-8"))
        if not isinstance(init_cdata, dict):
            return {"added": [], "updated": [], "revoked": [], "restored": [], "probed": {}}
    except (OSError, ValueError):
        return {"added": [], "updated": [], "revoked": [], "restored": [], "probed": {}}

    init_rem: dict[str, Any] = {}
    if remotes_file.is_file():
        try:
            loaded_rem = json.loads(remotes_file.read_text(encoding="utf-8"))
            if isinstance(loaded_rem, dict):
                init_rem = loaded_rem
        except (OSError, ValueError):
            init_rem = {}

    init_creds = init_rem.get("credentials") if isinstance(init_rem.get("credentials"), dict) else {}
    pairs_to_probe: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    probed_map: dict[tuple[str, str], tuple[dict[str, Any] | None, str]] = {}

    for item in init_cdata.get("vaults") or ():
        if not isinstance(item, dict) or item.get("kind") != "remote":
            continue
        if bool(item.get("disconnected")):
            continue
        vid = str(item.get("id") or "").strip()
        gw = str(item.get("gateway_url") or "").strip().rstrip("/")
        tok_row = init_creds.get(vid) if isinstance(init_creds.get(vid), dict) else {}
        tok = str((tok_row or {}).get("token") or "").strip()
        if not gw or not tok:
            continue
        key = (gw, tok)
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        if pre_probed is not None and key in pre_probed:
            probed_map[key] = pre_probed[key]
        else:
            pairs_to_probe.append(key)

    if not seen_pairs:
        return {"added": [], "updated": [], "revoked": [], "restored": [], "probed": {}}

    if pairs_to_probe:
        def _probe_one(k: tuple[str, str]) -> tuple[tuple[str, str], dict[str, Any] | None, str]:
            gw_u, tok_u = k
            try:
                return k, probe_remote_gateway(gw_u, tok_u, timeout=timeout), ""
            except Exception as exc:
                return k, None, str(exc)

        with ThreadPoolExecutor(max_workers=min(4, len(pairs_to_probe))) as pool:
            for k, res_p, err_s in pool.map(_probe_one, pairs_to_probe):
                probed_map[k] = (res_p, err_s)

    ok_probes = {k: v[0] for k, v in probed_map.items() if isinstance(v[0], dict)}
    if not ok_probes:
        return {"added": [], "updated": [], "revoked": [], "restored": [], "probed": probed_map}

    added_ids: list[str] = []
    updated_ids: list[str] = []
    revoked_ids: list[str] = []
    restored_ids: list[str] = []
    cfg_dir.mkdir(parents=True, exist_ok=True)
    with file_lock(lock_file, blocking=True):
        try:
            cdata = json.loads(console_file.read_text(encoding="utf-8"))
            if not isinstance(cdata, dict):
                return {"added": [], "updated": [], "revoked": [], "restored": [], "probed": probed_map}
        except (OSError, ValueError):
            return {"added": [], "updated": [], "revoked": [], "restored": [], "probed": probed_map}

        rem_doc: dict[str, Any] = {"version": 2, "credentials": {}, "nodes": {}}
        if remotes_file.is_file():
            try:
                loaded = json.loads(remotes_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    rem_doc = loaded
            except (OSError, ValueError):
                return {"added": [], "updated": [], "revoked": [], "restored": [], "probed": probed_map}

        vaults = list(cdata.get("vaults") or [])
        creds = dict(rem_doc.get("credentials") or {})
        ignored_raw = rem_doc.get("ignored_remote_vaults")
        ignored_map: dict[str, list[str]] = (
            {str(k).rstrip("/"): [str(x).strip() for x in (v or []) if str(x).strip()] for k, v in ignored_raw.items() if isinstance(v, list)}
            if isinstance(ignored_raw, dict)
            else {}
        )

        # Build live map of active (gw, tok) pairs and sibling instance_ids under lock
        active_pairs: set[tuple[str, str]] = set()
        pair_existing_vaults: dict[tuple[str, str], list[dict[str, Any]]] = {}
        gw_existing_by_rvid: dict[tuple[str, str], dict[str, Any]] = {}
        gw_instance_id: dict[str, str] = {}
        existing_ids: set[str] = set()
        for v in vaults:
            if not isinstance(v, dict):
                continue
            vid = str(v.get("id") or "").strip()
            if vid:
                existing_ids.add(vid)
            if v.get("kind") != "remote":
                continue
            gw = str(v.get("gateway_url") or "").strip().rstrip("/")
            rvid = str(v.get("remote_vault_id") or vid).strip()
            if gw and rvid:
                gw_existing_by_rvid[(gw, rvid)] = v
            if gw and v.get("instance_id") and gw not in gw_instance_id:
                gw_instance_id[gw] = str(v.get("instance_id")).strip()
            if bool(v.get("disconnected")):
                continue
            tok_row = creds.get(vid) if isinstance(creds.get(vid), dict) else {}
            tok = str((tok_row or {}).get("token") or "").strip()
            if gw and tok:
                active_pairs.add((gw, tok))
                pair_existing_vaults.setdefault((gw, tok), []).append(v)

        if isinstance(assistant_runtime, dict):
            cur_base = str(assistant_runtime.get("base_url") or "").strip().rstrip("/")
            cur_model = str(assistant_runtime.get("model") or "").strip()
        else:
            asst_obj = cdata.get("assistant") if isinstance(cdata.get("assistant"), dict) else {}
            acfg = asst_obj.get("llm") if isinstance(asst_obj.get("llm"), dict) else {}
            if str(acfg.get("mode") or "inherit").strip().lower() == "custom":
                cur_base = str(acfg.get("base_url") or "").strip().rstrip("/")
                cur_model = str(acfg.get("model") or "").strip()
            else:
                lcfg = cdata.get("llm") if isinstance(cdata.get("llm"), dict) and cdata.get("llm") else (cdata.get("llm_compiler") if isinstance(cdata.get("llm_compiler"), dict) else {})
                cur_base = str(lcfg.get("base_url") or "").strip().rstrip("/")
                cur_model = str(lcfg.get("model") or "").strip()
        cur_local = bool(cur_base and is_local_llm_url(cur_base))

        tx = _StateTx(console=cdata, remotes=rem_doc, tokens={}, save_console=False, save_remotes=False)
        for (gw, tok), probed in ok_probes.items():
            # Never resurrect a gateway that was disconnected while probing
            if (gw, tok) not in active_pairs:
                continue
            ignored_rvids = set(ignored_map.get(gw) or [])
            probed_rvids: set[str] = set()
            for rv in probed.get("vaults") or ():
                if not isinstance(rv, dict):
                    continue
                rvid = str(rv.get("remote_vault_id") or rv.get("id") or "").strip()
                if not rvid:
                    continue
                probed_rvids.add(rvid)
                existing_entry = gw_existing_by_rvid.get((gw, rvid))
                meta_patch = {
                    "name": rv["name"],
                    "layout": rv["layout"],
                    "remote_uid": probed.get("uid") or (existing_entry.get("remote_uid", "") if existing_entry else ""),
                    "remote_groups": list(probed.get("groups") or (existing_entry.get("remote_groups") if existing_entry else []) or []),
                    "cached_docs": rv["docs"],
                    "cached_sections": rv["sections"],
                    "cached_sensitive": bool(rv.get("sensitive") is True),
                    "cached_vault_llm_egress": str(rv.get("vault_llm_egress") or rv.get("llm_egress") or "undeclared"),
                    "cached_llm_egress": str(rv.get("llm_egress") or "undeclared"),
                    "cached_domain_profile": dict(rv.get("domain_profile") or {}),
                    "cached_supports_search": bool(rv.get("supports_search") is True),
                    "cached_supports_visual": bool(rv.get("supports_visual") is True),
                    "cached_generated_at": str(rv.get("generated_at") or ""),
                }
                if existing_entry is not None:
                    if bool(existing_entry.get("disconnected")):
                        continue
                    was_revoked = bool(existing_entry.get("access_revoked"))
                    old_sens = bool(existing_entry.get("cached_sensitive") is True)
                    old_egress = str(existing_entry.get("cached_llm_egress") or "undeclared").strip().lower()
                    new_sens = bool(rv.get("sensitive") is True)
                    new_egress = resolve_effective_llm_egress(
                        str(rv.get("llm_egress") or ""),
                        vault_sensitive=new_sens,
                    )
                    evid = str(existing_entry.get("id") or rvid)
                    if was_revoked:
                        existing_entry.pop("access_revoked", None)
                        existing_entry.pop("access_revoked_at", None)
                        existing_entry.pop("access_revoked_reason", None)
                        existing_entry.update(meta_patch)
                        if (new_egress == "allow" and not new_sens) or (new_egress == "only_local" and cur_local):
                            _enable_vault_in_tx(tx, evid, base_url=cur_base, model=cur_model)
                        restored_ids.append(evid)
                        tx.save_console = True
                        continue
                    if any(existing_entry.get(mk) != mv for mk, mv in meta_patch.items()):
                        existing_entry.update(meta_patch)
                        updated_ids.append(evid)
                        tx.save_console = True
                    if (old_egress != new_egress or old_sens != new_sens) and (
                        (new_egress == "allow" and not new_sens) or (new_egress == "only_local" and cur_local)
                    ):
                        _enable_vault_in_tx(
                            tx,
                            evid,
                            base_url=cur_base,
                            model=cur_model,
                        )
                        tx.save_console = True
                    continue
                if rvid in ignored_rvids:
                    continue
                if rvid not in existing_ids:
                    local_id = rvid
                else:
                    local_id = _slugify_vault_id(f"{rvid}-remote", existing_ids)
                existing_ids.add(local_id)
                new_entry: dict[str, Any] = {
                    "id": local_id,
                    "kind": "remote",
                    "remote_vault_id": rvid,
                    "gateway_url": gw,
                    **meta_patch,
                    "added_at": _now_iso(),
                }
                if gw in gw_instance_id:
                    new_entry["instance_id"] = gw_instance_id[gw]
                vaults.append(new_entry)
                gw_existing_by_rvid[(gw, rvid)] = new_entry
                creds[local_id] = {"token": tok, "updated_at": _now_iso()}
                is_sens = bool(rv.get("sensitive") is True)
                eff_egress = resolve_effective_llm_egress(
                    str(rv.get("llm_egress") or ""),
                    vault_sensitive=is_sens,
                )
                if (eff_egress == "allow" and not is_sens) or (eff_egress == "only_local" and cur_local):
                    _enable_vault_in_tx(tx, local_id, base_url=cur_base, model=cur_model)
                added_ids.append(local_id)
                tx.save_console = True
                tx.save_remotes = True

            raw_av = probed.get("allowed_vaults")
            av_list = [str(x).strip() for x in raw_av if str(x).strip()] if isinstance(raw_av, list) else []
            for existing_v in pair_existing_vaults.get((gw, tok), []):
                if bool(existing_v.get("disconnected")):
                    continue
                ervid = str(existing_v.get("remote_vault_id") or existing_v.get("id") or "").strip()
                if ervid in probed_rvids:
                    continue
                if av_list and "*" not in av_list and ervid not in av_list:
                    reason = "服务端令牌已收回该知识库的访问权限"
                else:
                    reason = f"远端网关未授权或已停止共享知识库 '{ervid}'"
                evid = str(existing_v.get("id") or ervid).strip()
                if not bool(existing_v.get("access_revoked")):
                    existing_v["access_revoked"] = True
                    existing_v["access_revoked_at"] = _now_iso()
                    existing_v["access_revoked_reason"] = reason
                    asst_obj_mut = tx.console.get("assistant")
                    if isinstance(asst_obj_mut, dict) and isinstance(asst_obj_mut.get("enabled_vaults"), dict):
                        asst_obj_mut["enabled_vaults"].pop(evid, None)
                    revoked_ids.append(evid)
                    tx.save_console = True
                elif str(existing_v.get("access_revoked_reason") or "") != reason:
                    existing_v["access_revoked_reason"] = reason
                    tx.save_console = True

        if tx.save_console:
            tx.console["vaults"] = vaults
            _atomic_write_json(console_file, tx.console)
        if tx.save_remotes:
            rem_doc["credentials"] = creds
            _atomic_write_json(remotes_file, rem_doc, private_mode=True)

    return {
        "added": added_ids,
        "updated": updated_ids,
        "revoked": revoked_ids,
        "restored": restored_ids,
        "probed": probed_map,
    }


def build_standalone_gateway_context(
    config_dir: Path | str | None = None,
    *,
    token_file: Path | str | None = None,
    registry: TokenRegistry | None = None,
) -> dict[str, Any]:
    """Load shared instance identity, telemetry, and cross-process OTP pairing redemption for `wctx gateway`."""
    base = config_dir or os.environ.get("WCTX_HOME") or (Path.home() / ".wiki-context")
    cfg_dir = Path(base).expanduser().resolve()
    console_file = cfg_dir / "console.json"
    tok_path = Path(token_file).expanduser().resolve() if token_file else (cfg_dir / "tokens.json")
    lock_path = cfg_dir / ".state.lock"

    instance_id = ""
    if console_file.is_file():
        try:
            cdata = json.loads(console_file.read_text(encoding="utf-8"))
            if isinstance(cdata, dict):
                instance_id = str(cdata.get("instance_id") or "").strip()
        except (OSError, ValueError):
            pass

    host_secret = ""
    if tok_path.is_file():
        try:
            tdata = json.loads(tok_path.read_text(encoding="utf-8"))
            if isinstance(tdata, dict):
                host_secret = str(tdata.get("host_secret") or "").strip()
        except (OSError, ValueError):
            pass

    fp = compute_host_fingerprint(instance_id, host_secret) if (instance_id and host_secret) else ""
    pairing_mgr = PairingManager(storage_path=cfg_dir / "pairing_tickets.json")
    telemetry = TelemetryStore(
        db_path=cfg_dir / "telemetry.sqlite",
        async_writer=True,
        enabled=is_telemetry_enabled(),
    )

    def _redeem_fn(otp_id: str, otp_secret: str, client_label: str = "Paired Device") -> dict[str, Any]:
        try:
            grant = pairing_mgr.redeem_otp(otp_id, otp_secret)
            bound_tid = str(grant.get("token_id") or "").strip()
            if bound_tid:
                with file_lock(lock_path, blocking=True):
                    raw_tok, pub_rec = _resolve_bound_pairing_token_locked(
                        cfg_dir,
                        tok_path,
                        bound_tid,
                        expected_sha256=str(grant.get("token_sha256") or ""),
                    )
                if registry is not None:
                    registry.force_reload()
                return {
                    "token": raw_tok,
                    "record": pub_rec,
                    "instance_id": instance_id,
                    "fp": fp,
                }
            clean_lbl = (client_label or "Paired Device").strip()[:48]
            uid_slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", clean_lbl.lower()).strip("-") or "peer"
            tok_res = _mint_token_into_file(
                tok_path,
                lock_path,
                uid=f"peer-{uid_slug}-{secrets.token_hex(2)}",
                label=f"Paired: {clean_lbl}",
                groups=grant["groups"],
                allowed_vaults=grant["allowed_vaults"],
                llm_egress_policy=str(grant.get("llm_egress_policy") or ""),
                scopes=list(grant.get("scopes") or ["kb:context"]),
            )
            if registry is not None:
                registry.force_reload()
            return {
                "token": tok_res["token"],
                "record": tok_res["record"],
                "instance_id": instance_id,
                "fp": fp,
            }
        except ValueError as first_err:
            # Fallback for live pre-upgrade `wctx ui` daemons holding OTP tickets only in RAM
            if "invalid, already used, or expired" in str(first_err):
                live = probe_live_daemon(cfg_dir)
                if isinstance(live, dict) and int(live.get("port") or 0) > 0:
                    resp = _http_json_request(
                        f"http://127.0.0.1:{int(live['port'])}/v1/pair/exchange",
                        method="POST",
                        payload={
                            "otp_id": otp_id,
                            "otp_secret": otp_secret,
                            "client_label": client_label,
                        },
                        timeout=3.0,
                    )
                    if registry is not None:
                        registry.force_reload()
                    if isinstance(resp, dict):
                        return resp
            raise first_err

    return {
        "instance_id": instance_id,
        "fp": fp,
        "on_redeem_pairing": _redeem_fn,
        "telemetry": telemetry,
    }


def _resolve_remote_host(inst_id: str, gw_url: str, nodes: dict[str, Any]) -> str:
    if inst_id and isinstance(nodes.get(inst_id), dict):
        host = str(nodes[inst_id].get("host") or "").strip()
        if host:
            return host
    gw_norm = gw_url.strip().rstrip("/")
    if gw_norm:
        for node in nodes.values():
            if not isinstance(node, dict):
                continue
            active = str(node.get("active_url") or "").strip().rstrip("/")
            urls = [str(u).strip().rstrip("/") for u in (node.get("urls") or []) if str(u).strip()]
            if gw_norm == active or gw_norm in urls:
                host = str(node.get("host") or "").strip()
                if host:
                    return host
    return ""


def _resolve_remote_instance_id(gw_url: str, vaults: list[Any], nodes: dict[str, Any]) -> str:
    gw_norm = gw_url.strip().rstrip("/")
    if not gw_norm:
        return ""
    for v in vaults:
        if isinstance(v, dict) and v.get("kind") == "remote":
            if str(v.get("gateway_url") or "").strip().rstrip("/") == gw_norm:
                inst = str(v.get("instance_id") or "").strip()
                if inst:
                    return inst
    for nid, node in nodes.items():
        if not isinstance(node, dict):
            continue
        active = str(node.get("active_url") or "").strip().rstrip("/")
        urls = [str(u).strip().rstrip("/") for u in (node.get("urls") or []) if str(u).strip()]
        if gw_norm == active or gw_norm in urls:
            return str(node.get("instance_id") or nid or "").strip()
    return ""


class ConsoleState:
    """Thread-safe persistence & orchestration layer for the `wiki-context` Control Console."""

    REMOTE_PROBE_TTL_SEC = 15.0

    def __init__(
        self,
        *,
        config_dir: Path | str | None = None,
        extra_vault_specs: dict[str, Path] | None = None,
        client_home: Path | None = None,
        enable_watcher: bool = True,
        defer_vault_hydration: bool = False,
        dingtalk_sched_tick_sec: float = 60.0,
        dingtalk_sched_startup_delay_sec: float = 45.0,
        remote_sync_interval_sec: float = 60.0,
    ):
        base = config_dir or os.environ.get("WCTX_HOME") or (Path.home() / ".wiki-context")
        self.config_dir = Path(base).expanduser().resolve()
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.console_file = self.config_dir / "console.json"
        self.tokens_file = self.config_dir / "tokens.json"
        self.remotes_file = self.config_dir / "remotes.json"
        self.llm_secret_file = self.config_dir / "llm_secret.json"
        self.state_lock_file = self.config_dir / ".state.lock"
        self.client_home = client_home
        self._lock = threading.RLock()
        self._lan_server: _HighBacklogHTTPServer | None = None
        self._lan_conflict: str = ""
        self._udp_responder: LanDiscoveryResponder | None = None
        self._remote_probe_cache: dict[tuple[str, str], tuple[float, dict[str, Any] | None, str]] = {}
        self._jobs: dict[str, dict[str, Any]] = {}
        self._active_compile_jobs: dict[str, str] = {}
        self._active_sync_jobs: dict[str, str] = {}
        self._active_digest_jobs: dict[str, str] = {}
        self._job_threads: dict[str, threading.Thread] = {}
        self._redaction_threads: dict[str, threading.Thread] = {}
        self._pending_watcher_resync: set[str] = set()
        self._cooldown_timers: dict[str, threading.Timer] = {}
        self._job_cancel_events: dict[str, threading.Event] = {}
        self._compile_finished_ts: dict[str, float] = {}
        self._compile_plan_cache: dict[str, tuple[tuple[str, int, bool, bool], dict[str, int]]] = {}
        self._storage_bytes_cache: dict[str, tuple[str, float, dict[str, int]]] = {}
        self._unsynced_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._profile_gen_inflight: set[str] = set()
        self._job_lock = threading.Lock()
        self._sync_trigger_tls = threading.local()
        self._closed = False
        self._hydrating_vaults: set[str] = set()
        self._vault_access_errors: dict[str, str] = {}
        self._assistant_sessions = AssistantSessionManager()
        self._tool_support_cache = ToolSupportCache()
        self.conversations = ConversationStore(self.config_dir / "conversations")
        self.workspaces = SessionWorkspaceManager(workspaces_root=self.config_dir / "workspaces")
        self.dws_bin = DwsBinaryManager(self.config_dir)
        self.dws_runner = DwsReadOnlyRunner(self.dws_bin)
        self.dingtalk_login = DingTalkLoginManager(self.dws_bin, self.dws_runner)
        self._dt_sched_stop = threading.Event()
        self._dt_sched_wake = threading.Event()
        self._dt_sched_running = False
        self._dt_sched_manual_sweep = False
        self._dt_sched_manual_force = False
        self._dt_sched_backoff_until: dict[str, float] = {}
        self._dt_sched_fail_streak: dict[str, int] = {}
        self._dt_sched_tick_sec = max(0.05, float(dingtalk_sched_tick_sec))
        self._dt_sched_startup_delay_sec = max(0.0, float(dingtalk_sched_startup_delay_sec))
        self._dt_sched_thread: threading.Thread | None = None
        self._feishu_token_locks: dict[str, threading.Lock] = {}
        self._feishu_oauth_states: dict[str, dict[str, Any]] = {}
        self._feishu_qr_sessions: dict[str, dict[str, Any]] = {}
        self._remote_sync_stop = threading.Event()
        self._remote_sync_interval_sec = max(0.05, float(remote_sync_interval_sec))
        self._remote_sync_thread: threading.Thread | None = None
        self._assistant_stream_timeout = DEFAULT_STREAM_READ_TIMEOUT
        self._assistant_plain_timeout = DEFAULT_PLAIN_READ_TIMEOUT
        self._assistant_total_timeout = DEFAULT_TOTAL_TIMEOUT
        self._pdf_page_cache: OrderedDict[tuple[str, int, int, int], bytes] = OrderedDict()
        self._pdf_page_cache_lock = threading.Lock()

        self._bootstrap_files(extra_vault_specs or {})
        self.admin_auth = AdminAuthStore(
            self.config_dir,
            lock=self._lock,
            state_lock_file=self.state_lock_file,
        )
        self.admin_auth.ensure_initialized()
        init_data = self._load_console_data()
        tok_data = self._load_tokens_doc()
        self.instance_id = str(init_data.get("instance_id") or "")
        self.fp = compute_host_fingerprint(self.instance_id, str(tok_data.get("host_secret") or ""))
        self.pairing = PairingManager(storage_path=self.config_dir / "pairing_tickets.json")
        self.telemetry = TelemetryStore(
            db_path=self.config_dir / "telemetry.sqlite",
            async_writer=True,
            enabled=is_telemetry_enabled(),
        )
        self.token_registry = TokenRegistry(token_file=self.tokens_file)

        local_specs: list[tuple[str, str]] = []
        for item in init_data.get("vaults", []):
            if not isinstance(item, dict) or item.get("kind") == "remote":
                continue
            vid = str(item.get("id") or "").strip()
            raw_p = str(item.get("path") or "").strip()
            if vid and raw_p:
                local_specs.append((vid, raw_p))

        initial_map: dict[str, Path] = {}
        if defer_vault_hydration and local_specs:
            self._hydrating_vaults = {vid for vid, _ in local_specs}
        else:
            for vid, raw_p in local_specs:
                try:
                    vpath = Path(raw_p).expanduser().resolve()
                    if vpath.is_dir():
                        cfg = VaultConfig.load(vpath)
                        if (cfg.index_root / "current.json").is_file() or (cfg.index_root / "bm25.sqlite").is_file():
                            initial_map[vid] = vpath
                except PermissionError as exc:
                    self._vault_access_errors[vid] = f"无文件夹读取权限: {exc}"
                except Exception:
                    pass

        self.gateway = MultiVaultGateway(
            initial_map,
            tokens=self.token_registry,
            allow_empty_vaults=True,
            telemetry=self.telemetry,
            instance_id=self.instance_id,
            fp=self.fp,
            on_redeem_pairing=self.redeem_pairing_ticket,
            enforce_sensitive_env=False,
            config_dir=self.config_dir,
        )

        self._watcher = VaultWatcherManager(
            on_change=lambda vid: self.start_sync_job(vid, force=False, trigger="watcher"),
        )
        def _list_local_enrichment_vaults() -> list[tuple[str, Path]]:
            pairs: list[tuple[str, Path]] = []
            with self._lock:
                items = list(self._load_console_data().get("vaults") or [])
            for item in items:
                if not isinstance(item, dict) or item.get("kind") == "remote":
                    continue
                vid_i = str(item.get("id") or "").strip()
                raw_pi = str(item.get("path") or "").strip()
                if vid_i and raw_pi:
                    try:
                        vp = Path(raw_pi).expanduser().resolve()
                        if vp.is_dir():
                            pairs.append((vid_i, vp))
                    except OSError:
                        continue
            return pairs

        self._enrichment_scheduler = EnrichmentScheduler(
            list_vaults_fn=_list_local_enrichment_vaults,
            config_dir=self.config_dir,
            on_reindexed=self._on_enrichment_reindexed,
        )
        if defer_vault_hydration and local_specs:
            def _hydrate_worker() -> None:
                for vid, raw_p in local_specs:
                    try:
                        has_index = False
                        vpath: Path | None = None
                        try:
                            vpath = Path(raw_p).expanduser().resolve()
                            if vpath.is_dir():
                                cfg = VaultConfig.load(vpath)
                                has_index = (cfg.index_root / "current.json").is_file() or (cfg.index_root / "bm25.sqlite").is_file()
                            self._vault_access_errors.pop(vid, None)
                        except PermissionError:
                            self._vault_access_errors[vid] = (
                                "无文件夹访问权限（请在 系统设置 -> 隐私与安全性 -> 文件与文件夹 中允许 wiki-context）"
                            )
                            continue
                        except Exception:
                            continue
                        if vpath is not None and has_index:
                            try:
                                self.gateway.upsert_vault(vid, vpath)
                            except Exception:
                                pass
                    finally:
                        with self._lock:
                            self._hydrating_vaults.discard(vid)
                try:
                    self._refresh_watcher_targets()
                    if enable_watcher:
                        self._watcher.start()
                        self._enrichment_scheduler.start()
                        self._start_dingtalk_scheduler()
                        self._start_remote_sync_loop()
                        self._trigger_startup_profile_backfill([vid for vid, _ in local_specs])
                except Exception:
                    pass

            threading.Thread(target=_hydrate_worker, name="wctx-vault-hydrator", daemon=True).start()
        else:
            self._refresh_watcher_targets(init_data)
            if enable_watcher:
                self._watcher.start()
                self._enrichment_scheduler.start()
                self._start_dingtalk_scheduler()
                self._start_remote_sync_loop()
                self._trigger_startup_profile_backfill([vid for vid, _ in local_specs])

        lan_cfg = init_data.get("lan_gateway")
        if isinstance(lan_cfg, dict) and lan_cfg.get("enabled"):
            try:
                self.start_lan_gateway(
                    host=str(lan_cfg.get("host") or "0.0.0.0"),
                    port=int(lan_cfg.get("port") or 8090),
                    persist=False,
                )
            except Exception as exc:
                self._lan_conflict = str(exc)

    def close(self) -> None:
        self._dt_sched_stop.set()
        self._dt_sched_wake.set()
        self._remote_sync_stop.set()
        sched_thread = self._dt_sched_thread
        if sched_thread is not None and sched_thread.is_alive() and sched_thread is not threading.current_thread():
            sched_thread.join(timeout=3.0)
        rem_thread = self._remote_sync_thread
        if rem_thread is not None and rem_thread.is_alive() and rem_thread is not threading.current_thread():
            rem_thread.join(timeout=3.0)
        self._watcher.stop()
        try:
            self._enrichment_scheduler.stop()
        except Exception:
            pass
        with self._job_lock:
            self._closed = True
            timers = list(self._cooldown_timers.values())
            self._cooldown_timers.clear()
            self._pending_watcher_resync.clear()
            red_threads = list(self._redaction_threads.values())
        for t in timers:
            try:
                t.cancel()
            except Exception:
                pass
        for rt in red_threads:
            if rt.is_alive() and rt is not threading.current_thread():
                rt.join(timeout=10.0)
        self._shutdown_lan_server()
        try:
            self.workspaces.cleanup_all_ephemeral()
        except Exception:
            pass
        try:
            self.dingtalk_login.shutdown()
        except Exception:
            pass
        self.gateway.close()
        self.telemetry.close()

    @property
    def vaults_dir(self) -> Path:
        """Managed workspace root for zero-invasion external-source vaults."""
        env_dir = (os.environ.get("WCTX_VAULTS_DIR") or "").strip()
        if env_dir:
            return Path(env_dir).expanduser().resolve()
        cfg_dir = str(self._load_console_data().get("vaults_dir") or "").strip()
        if cfg_dir:
            return Path(cfg_dir).expanduser().resolve()
        return (self.config_dir / "vaults").resolve()

    def _shutdown_lan_server(self) -> None:
        if self._udp_responder is not None:
            try:
                self._udp_responder.stop()
            except Exception:
                pass
            self._udp_responder = None
        with self._lock:
            srv = self._lan_server
            self._lan_server = None
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass

    def _bootstrap_files(self, extra_vault_specs: dict[str, Path]) -> None:
        with file_lock(self.state_lock_file, blocking=True):
            if not self.tokens_file.is_file():
                _atomic_write_json(
                    self.tokens_file,
                    {"version": 2, "host_secret": secrets.token_hex(24), "tokens": [], "acl": {}},
                    private_mode=True,
                )
            else:
                tok_doc = self._load_tokens_doc()
                if not tok_doc.get("host_secret"):
                    tok_doc["host_secret"] = secrets.token_hex(24)
                    tok_doc["version"] = 2
                    _atomic_write_json(self.tokens_file, tok_doc, private_mode=True)

            if not self.console_file.is_file():
                discovered = discover_vaults_from_clients(home=self.client_home)
                vault_rows: list[dict[str, Any]] = []
                seen_ids: set[str] = set()
                seen_paths: set[str] = set()
                for row in discovered:
                    vp = str(Path(row["path"]).resolve())
                    if vp in seen_paths:
                        continue
                    vid = row["id"] if row["id"] not in seen_ids else _slugify_vault_id(row["id"], seen_ids)
                    seen_ids.add(vid)
                    seen_paths.add(vp)
                    vault_rows.append({"id": vid, "path": vp, "added_at": _now_iso()})
                for vid, vpath in extra_vault_specs.items():
                    vp = str(vpath.resolve())
                    if vp in seen_paths:
                        continue
                    use_id = vid if vid not in seen_ids else _slugify_vault_id(vid, seen_ids)
                    seen_ids.add(use_id)
                    seen_paths.add(vp)
                    vault_rows.append({"id": use_id, "path": vp, "added_at": _now_iso()})
                _atomic_write_json(
                    self.console_file,
                    {
                        "version": 2,
                        "instance_id": f"inst_{secrets.token_hex(6)}",
                        "watched_vaults": [],
                        "vaults": vault_rows,
                    },
                )
            else:
                data = self._load_console_data()
                migrated, changed = ensure_schema_version(
                    data,
                    target_version=2,
                    migrator=lambda d, _v: {
                        **d,
                        "instance_id": d.get("instance_id") or f"inst_{secrets.token_hex(6)}",
                        "watched_vaults": list(d.get("watched_vaults") or []),
                    },
                    source_path=self.console_file,
                )
                data = migrated
                if not data.get("instance_id"):
                    data["instance_id"] = f"inst_{secrets.token_hex(6)}"
                    changed = True
                if extra_vault_specs:
                    vault_rows = list(data.get("vaults") or [])
                    seen_ids = {str(x.get("id")) for x in vault_rows}
                    seen_paths = {str(Path(str(x.get("path"))).resolve()) for x in vault_rows if x.get("path")}
                    for vid, vpath in extra_vault_specs.items():
                        vp = str(vpath.resolve())
                        if vp in seen_paths:
                            continue
                        use_id = vid if vid not in seen_ids else _slugify_vault_id(vid, seen_ids)
                        seen_ids.add(use_id)
                        seen_paths.add(vp)
                        vault_rows.append({"id": use_id, "path": vp, "added_at": _now_iso()})
                        changed = True
                    data["vaults"] = vault_rows
                if changed:
                    _atomic_write_json(self.console_file, data)

    def _load_console_data(self) -> dict[str, Any]:
        if not self.console_file.is_file():
            return {"version": 2, "instance_id": "", "watched_vaults": [], "vaults": []}
        try:
            d = json.loads(self.console_file.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                if not isinstance(d.get("vaults"), list):
                    d["vaults"] = []
                if not isinstance(d.get("watched_vaults"), list):
                    d["watched_vaults"] = []
                return d
        except (OSError, ValueError):
            pass
        return {"version": 2, "instance_id": "", "watched_vaults": [], "vaults": []}

    def _save_console_data(self, data: dict[str, Any]) -> None:
        with file_lock(self.state_lock_file, blocking=True):
            _atomic_write_json(self.console_file, data)

    def _mutate_state(
        self,
        fn: Callable[[_StateTx], Any],
        *,
        touch_remotes: bool = False,
        touch_tokens: bool = False,
    ) -> Any:
        """Atomically read-modify-write state files under fixed lock order ``_lock -> file_lock``."""
        need_token_reload = False
        with self._lock:
            with file_lock(self.state_lock_file, blocking=True):
                console_data = self._load_console_data()
                remotes_doc = self._load_remotes_doc() if touch_remotes else None
                tokens_doc = self._load_tokens_doc() if touch_tokens else None
                tx = _StateTx(
                    console=console_data,
                    remotes=remotes_doc,
                    tokens=tokens_doc,
                )
                result = fn(tx)
                if tx.save_console:
                    _atomic_write_json(self.console_file, tx.console)
                if tx.save_remotes and tx.remotes is not None:
                    tx.remotes.setdefault("version", 2)
                    tx.remotes.setdefault("nodes", {})
                    _atomic_write_json(self.remotes_file, tx.remotes, private_mode=True)
                if tx.save_tokens and tx.tokens is not None:
                    _atomic_write_json(self.tokens_file, tx.tokens, private_mode=True)
                    need_token_reload = True
        if need_token_reload:
            self.token_registry.force_reload()
        return result

    def _load_tokens_doc(self) -> dict[str, Any]:
        if not self.tokens_file.is_file():
            return {"version": 2, "host_secret": "", "tokens": [], "acl": {}, "ip_policy": normalize_ip_policy(None)}
        try:
            d = json.loads(self.tokens_file.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                if not isinstance(d.get("tokens"), list):
                    d["tokens"] = []
                if not isinstance(d.get("acl"), dict):
                    d["acl"] = {}
                d["ip_policy"] = normalize_ip_policy(d.get("ip_policy"))
                return d
        except (OSError, ValueError):
            pass
        return {"version": 2, "host_secret": "", "tokens": [], "acl": {}, "ip_policy": normalize_ip_policy(None)}

    def _save_tokens_doc(self, doc: dict[str, Any]) -> None:
        with file_lock(self.state_lock_file, blocking=True):
            _atomic_write_json(self.tokens_file, doc, private_mode=True)
        self.token_registry.force_reload()

    def _load_remotes_doc(self) -> dict[str, Any]:
        if not self.remotes_file.is_file():
            return {"version": 2, "credentials": {}, "nodes": {}}
        try:
            d = json.loads(self.remotes_file.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                if not isinstance(d.get("credentials"), dict):
                    d["credentials"] = {}
                if not isinstance(d.get("nodes"), dict):
                    d["nodes"] = {}
                return d
        except (OSError, ValueError):
            pass
        return {"version": 2, "credentials": {}, "nodes": {}}

    def _save_remotes_doc(self, doc: dict[str, Any]) -> None:
        doc.setdefault("version", 2)
        doc.setdefault("nodes", {})
        with file_lock(self.state_lock_file, blocking=True):
            _atomic_write_json(self.remotes_file, doc, private_mode=True)

    def _refresh_watcher_targets(self, data: dict[str, Any] | None = None) -> None:
        doc = data if data is not None else self._load_console_data()
        watched = {str(x) for x in (doc.get("watched_vaults") or []) if str(x).strip()}
        target_map: dict[str, Path] = {}
        for item in doc.get("vaults") or []:
            if not isinstance(item, dict) or item.get("kind") == "remote":
                continue
            vid = str(item.get("id") or "").strip()
            raw_p = str(item.get("path") or "").strip()
            if vid in watched and raw_p:
                vp = Path(raw_p).expanduser().resolve()
                if vp.is_dir():
                    target_map[vid] = vp
        self._watcher.set_vaults(target_map)

    def get_remote_token(self, vault_id: str) -> str:
        with self._lock:
            creds = self._load_remotes_doc().get("credentials") or {}
            item = creds.get(vault_id)
            if isinstance(item, dict):
                return str(item.get("token") or "").strip()
        return ""

    # -- Built-in AI Compiler Agent & LLM Credentials ----------------------- #

    def _load_llm_secrets(self) -> dict[str, str]:
        empty = {
            "api_key": "",
            "api_key_base_url": "",
            "vlm_api_key": "",
            "assistant_api_key": "",
            "assistant_vlm_api_key": "",
        }
        if not self.llm_secret_file.is_file():
            return empty
        try:
            d = json.loads(self.llm_secret_file.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return {
                    "api_key": str(d.get("api_key") or "").strip(),
                    "api_key_base_url": str(d.get("api_key_base_url") or d.get("base_url") or "").strip(),
                    "vlm_api_key": str(d.get("vlm_api_key") or "").strip(),
                    "assistant_api_key": str(d.get("assistant_api_key") or "").strip(),
                    "assistant_vlm_api_key": str(d.get("assistant_vlm_api_key") or "").strip(),
                }
        except (OSError, ValueError):
            pass
        return empty

    def _load_llm_secret(self) -> str:
        return self._load_llm_secrets()["api_key"]

    def _save_llm_secrets(
        self,
        *,
        api_key: str | None = None,
        api_key_base_url: str | None = None,
        vlm_api_key: str | None = None,
        assistant_api_key: str | None = None,
        assistant_vlm_api_key: str | None = None,
    ) -> None:
        with file_lock(self.state_lock_file, blocking=True):
            cur = self._load_llm_secrets()
            next_main = cur["api_key"] if api_key is None else api_key.strip()
            if not next_main:
                next_main_url = ""
            elif api_key_base_url is not None:
                next_main_url = api_key_base_url.strip().rstrip("/")
            else:
                next_main_url = cur["api_key_base_url"]
            next_vlm = cur["vlm_api_key"] if vlm_api_key is None else vlm_api_key.strip()
            next_asst = cur["assistant_api_key"] if assistant_api_key is None else assistant_api_key.strip()
            next_asst_vlm = (
                cur["assistant_vlm_api_key"] if assistant_vlm_api_key is None else assistant_vlm_api_key.strip()
            )
            _atomic_write_json(
                self.llm_secret_file,
                {
                    "version": 1,
                    "api_key": next_main,
                    "api_key_base_url": next_main_url,
                    "vlm_api_key": next_vlm,
                    "assistant_api_key": next_asst,
                    "assistant_vlm_api_key": next_asst_vlm,
                    "updated_at": _now_iso(),
                },
                private_mode=True,
            )

    def _save_llm_secret(self, api_key: str) -> None:
        self._save_llm_secrets(api_key=api_key)

    @staticmethod
    def _mask_secret(raw: str) -> str:
        s = (raw or "").strip()
        if not s:
            return ""
        if len(s) <= 8:
            return s[:2] + "****"
        return f"{s[:5]}****{s[-4:]}"

    def _is_env_vlm_allowed_for_enabled_vaults(self, env_base_url: str) -> bool:
        """Allow ambient `WCTX_VLM_*` fallback only when no enabled vault forbids/restricts it."""
        clean_url = (env_base_url or "").strip()
        if not clean_url:
            return False
        try:
            data = self._load_console_data()
            if not isinstance(data, dict):
                return False
        except (OSError, ValueError):
            return False
        priv_set = {
            str(x).strip().lower()
            for x in (data.get("private_vaults") or [])
            if str(x).strip()
        }
        is_loop = _net_is_local_llm_url(clean_url)
        for rec in (data.get("vaults") or []):
            if not isinstance(rec, dict) or rec.get("enabled") is False:
                continue
            if str(rec.get("kind") or "local").strip().lower() == "remote":
                continue
            vpath_s = str(rec.get("path") or "").strip()
            vid_s = str(rec.get("id") or "").strip().lower()
            if not vpath_s:
                continue
            try:
                vcfg = VaultConfig.load(vpath_s, strict=True)
            except (OSError, ValueError):
                return False
            eff_eg = resolve_vault_llm_egress(vcfg.llm_egress, vault_sensitive=bool(vcfg.sensitive))
            if eff_eg == "forbid":
                return False
            is_priv = (vid_s in priv_set) or (str(vcfg.root).lower() in priv_set)
            if (eff_eg == "only_local" or bool(vcfg.sensitive) or is_priv) and not is_loop:
                return False
        return True

    def _resolve_llm_runtime(self) -> dict[str, Any]:
        with self._lock:
            data = self._load_console_data()
            cfg = data.get("llm_compiler") if isinstance(data.get("llm_compiler"), dict) else {}
            secrets_map = self._load_llm_secrets()
            saved_key = secrets_map["api_key"]
            saved_key_url = secrets_map["api_key_base_url"]
            vlm_saved_key = secrets_map["vlm_api_key"]

        preset_map = {p["id"]: p for p in LLM_PROVIDER_PRESETS}
        provider = str(cfg.get("provider") or "deepseek").strip().lower()
        if provider not in preset_map:
            provider = "custom"
        preset = preset_map[provider]
        protocol = str(cfg.get("protocol") or preset["protocol"] or "openai").strip().lower()
        base_url = str(cfg.get("base_url") or preset["base_url"] or "https://api.deepseek.com/v1").strip().rstrip("/")
        model = str(cfg.get("model") or preset["model"] or "deepseek-chat").strip()
        auto_compile = bool(cfg.get("auto_compile_on_sync", False))
        raw_max_items = cfg.get("max_items_per_run")
        if raw_max_items is None:
            max_items = 0
        else:
            parsed_max = int(raw_max_items)
            if parsed_max == 15 and not cfg.get("max_items_explicit"):
                max_items = 0
            else:
                max_items = max(0, min(10000, parsed_max))
        workers = max(1, min(16, int(cfg.get("workers") or 4)))
        max_tokens = max(256, min(16384, int(cfg.get("max_tokens") or 4096)))
        disable_thinking = bool(cfg.get("disable_thinking", provider == "local"))
        skip_csv = cfg["skip_csv"] if isinstance(cfg.get("skip_csv"), bool) else True
        project_rollup = cfg["project_rollup"] if isinstance(cfg.get("project_rollup"), bool) else True

        expected_key_origin = url_origin(saved_key_url) if saved_key_url else url_origin(base_url)
        cur_origin = url_origin(base_url)
        key_origin_ok = bool(expected_key_origin is not None and cur_origin is not None and expected_key_origin == cur_origin)
        eff_saved_key = saved_key if key_origin_ok else ""
        env_key = resolve_llm_api_key(base_url, protocol=protocol)

        eff_key = eff_saved_key or env_key
        key_optional = (provider == "local") or is_private_or_local_llm_url(base_url)
        key_source = "saved" if eff_saved_key else ("env" if env_key else ("local" if key_optional else "none"))
        main_ready = bool(base_url and model and (eff_key or key_optional))

        supports_vision = bool(cfg.get("supports_vision", False))
        vlm_protocol = str(cfg.get("vlm_protocol") or "openai").strip().lower()
        if vlm_protocol not in {"openai", "anthropic"}:
            vlm_protocol = "openai"
        vlm_base_url = str(cfg.get("vlm_base_url") or "").strip().rstrip("/")
        vlm_model = str(cfg.get("vlm_model") or "").strip()
        ocr_http_url = str(cfg.get("ocr_http_url") or "").strip().rstrip("/")
        ocr_cmd = str(cfg.get("ocr_cmd") or "").strip()
        asr_cmd = str(cfg.get("asr_cmd") or "").strip()

        vlm_eff_base = vlm_base_url or base_url
        vlm_same_endpoint = (not vlm_base_url) or (
            url_origin(vlm_base_url) is not None and url_origin(vlm_base_url) == cur_origin
        )
        vlm_env_key = resolve_llm_api_key(vlm_eff_base, protocol=vlm_protocol, vlm=True) if vlm_eff_base else ""
        vlm_eff_key = vlm_saved_key or vlm_env_key or (eff_key if vlm_same_endpoint else "")
        vlm_key_optional = bool(vlm_eff_base and is_private_or_local_llm_url(vlm_eff_base))

        env_vlm_candidate = None
        if not supports_vision and not vlm_model:
            explicit_disabled = ("supports_vision" in cfg and cfg.get("supports_vision") is False and not vlm_model)
            if not explicit_disabled:
                cand_env = HttpVLMProvider.from_env()
                if cand_env is not None and self._is_env_vlm_allowed_for_enabled_vaults(cand_env.base_url):
                    env_vlm_candidate = cand_env

        if supports_vision:
            vlm_mode = "reuse_main"
            vlm_ready = bool(main_ready)
        elif vlm_model:
            vlm_mode = "custom"
            vlm_ready = bool(vlm_eff_base and vlm_model and (vlm_eff_key or vlm_key_optional))
        elif env_vlm_candidate is not None:
            vlm_mode = "env"
            vlm_ready = True
        else:
            vlm_mode = "none"
            vlm_ready = False

        ocr_effective_cmd = ocr_cmd or os.environ.get("WCTX_OCR_CMD", "").strip()
        ocr_ready = bool(ocr_http_url or ocr_effective_cmd)
        asr_effective_cmd = asr_cmd or os.environ.get("WCTX_ASR_CMD", "").strip()
        asr_ready = bool(asr_effective_cmd)

        return {
            "provider": provider,
            "protocol": protocol,
            "base_url": base_url,
            "model": model,
            "api_key": eff_key,
            "has_api_key": bool(eff_key),
            "key_optional": key_optional,
            "api_key_masked": self._mask_secret(eff_key),
            "key_source": key_source,
            "ready": main_ready,
            "auto_compile_on_sync": auto_compile,
            "max_items_per_run": max_items,
            "workers": workers,
            "max_tokens": max_tokens,
            "disable_thinking": disable_thinking,
            "skip_csv": skip_csv,
            "project_rollup": project_rollup,
            "supports_vision": supports_vision,
            "vlm_mode": vlm_mode,
            "vlm_ready": vlm_ready,
            "vlm_protocol": vlm_protocol,
            "vlm_base_url": vlm_base_url,
            "vlm_model": vlm_model,
            "vlm_api_key": vlm_eff_key,
            "has_vlm_api_key": bool(vlm_saved_key),
            "vlm_api_key_masked": self._mask_secret(vlm_saved_key),
            "vlm_key_optional": vlm_key_optional,
            "ocr_http_url": ocr_http_url,
            "ocr_cmd": ocr_cmd,
            "ocr_ready": ocr_ready,
            "asr_cmd": asr_cmd,
            "asr_ready": asr_ready,
        }

    def _resolve_assistant_llm_runtime(self) -> dict[str, Any]:
        """Resolve effective LLM & VLM runtime for Q&A: dedicated ``assistant.llm`` (custom) or inherited compiler LLM."""
        compiler_rt = self._resolve_llm_runtime()
        with self._lock:
            data = self._load_console_data()
            asst = data.get("assistant") if isinstance(data.get("assistant"), dict) else {}
            acfg = asst.get("llm") if isinstance(asst.get("llm"), dict) else {}
            secrets_map = self._load_llm_secrets()
            saved_asst_key = secrets_map["assistant_api_key"]
            saved_asst_vlm_key = secrets_map["assistant_vlm_api_key"]

        mode = str(acfg.get("mode") or "inherit").strip().lower()
        if mode != "custom":
            out = dict(compiler_rt)
            out["llm_mode"] = "inherit"
            out["has_dedicated_api_key"] = bool(saved_asst_key)
        else:
            preset_map = {p["id"]: p for p in LLM_PROVIDER_PRESETS}
            provider = str(acfg.get("provider") or "deepseek").strip().lower()
            if provider not in preset_map:
                provider = "custom"
            preset = preset_map[provider]
            protocol = str(acfg.get("protocol") or preset["protocol"] or "openai").strip().lower()
            if protocol not in {"openai", "anthropic"}:
                protocol = "openai"
            base_url = str(acfg.get("base_url") or preset["base_url"] or "").strip().rstrip("/")
            model = str(acfg.get("model") or preset["model"] or "").strip()
            max_tokens = max(256, min(16384, int(acfg.get("max_tokens") or 4096)))
            disable_thinking = bool(acfg.get("disable_thinking", provider == "local"))

            env_key = resolve_llm_api_key(base_url, protocol=protocol) if base_url else ""
            # Reuse compiler saved key only if explicitly pointing to the exact same (scheme, host, port) origin
            same_as_compiler = bool(
                base_url
                and url_origin(base_url) is not None
                and url_origin(base_url) == url_origin(str(compiler_rt.get("base_url") or ""))
            )
            eff_key = saved_asst_key or env_key or (str(compiler_rt.get("api_key") or "") if same_as_compiler else "")
            key_optional = (provider == "local") or (bool(base_url) and is_private_or_local_llm_url(base_url))
            key_source = (
                "saved"
                if saved_asst_key
                else ("env" if env_key else ("inherited" if (eff_key and same_as_compiler) else ("local" if key_optional else "none")))
            )
            ready = bool(base_url and model and (eff_key or key_optional))

            out = {
                "llm_mode": "custom",
                "provider": provider,
                "protocol": protocol,
                "base_url": base_url,
                "model": model,
                "api_key": eff_key,
                "has_api_key": bool(eff_key),
                "has_dedicated_api_key": bool(saved_asst_key),
                "key_optional": key_optional,
                "api_key_masked": self._mask_secret(eff_key),
                "key_source": key_source,
                "ready": ready,
                "max_tokens": max_tokens,
                "disable_thinking": disable_thinking,
            }

        main_base = str(out.get("base_url") or "").strip().rstrip("/")
        main_proto = str(out.get("protocol") or "openai").strip().lower()
        main_key = str(out.get("api_key") or "")
        main_ready = bool(out.get("ready"))

        raw_vlm_mode = str(acfg.get("vlm_mode") or "").strip().lower()
        if raw_vlm_mode in {"inherit_compiler", "reuse_main", "custom", "disabled"}:
            vlm_mode = raw_vlm_mode
        elif acfg.get("supports_vision") is True:
            vlm_mode = "reuse_main"
        elif str(acfg.get("vlm_model") or "").strip():
            vlm_mode = "custom"
        else:
            vlm_mode = "inherit_compiler"

        supports_vision = False
        vlm_ready = False
        vlm_protocol = str(acfg.get("vlm_protocol") or "openai").strip().lower()
        if vlm_protocol not in {"openai", "anthropic"}:
            vlm_protocol = "openai"
        vlm_base_url = str(acfg.get("vlm_base_url") or "").strip().rstrip("/")
        vlm_model = str(acfg.get("vlm_model") or "").strip()
        vlm_api_key = ""
        vlm_key_optional = False
        has_vlm_api_key = bool(saved_asst_vlm_key)
        vlm_api_key_masked = self._mask_secret(saved_asst_vlm_key)
        effective_vlm_base_url = ""

        if vlm_mode == "disabled":
            supports_vision = False
            vlm_ready = False
            effective_vlm_base_url = ""
        elif vlm_mode == "reuse_main":
            supports_vision = True
            vlm_ready = bool(main_ready)
            vlm_protocol = main_proto
            vlm_api_key = main_key
            effective_vlm_base_url = main_base
            vlm_key_optional = bool(main_base and is_private_or_local_llm_url(main_base))
        elif vlm_mode == "custom":
            # Never inherit compiler_rt["supports_vision"] in custom mode
            supports_vision = bool(acfg.get("supports_vision", False))
            vlm_eff_base = vlm_base_url or main_base
            vlm_same_endpoint = (not vlm_base_url) or (vlm_base_url == main_base)
            vlm_env_key = resolve_llm_api_key(vlm_eff_base, protocol=vlm_protocol, vlm=True) if vlm_eff_base else ""
            vlm_api_key = saved_asst_vlm_key or vlm_env_key or (main_key if vlm_same_endpoint else "")
            vlm_key_optional = bool(vlm_eff_base and is_private_or_local_llm_url(vlm_eff_base))
            vlm_ready = bool(vlm_eff_base and vlm_model and (vlm_api_key or vlm_key_optional)) or bool(
                supports_vision and main_ready
            )
            effective_vlm_base_url = vlm_eff_base if (vlm_eff_base and (vlm_model or supports_vision)) else vlm_base_url
            vlm_api_key_masked = self._mask_secret(saved_asst_vlm_key or vlm_api_key)
        else:  # vlm_mode == "inherit_compiler"
            comp_vlm_model = str(compiler_rt.get("vlm_model") or "").strip()
            comp_vlm_proto = str(compiler_rt.get("vlm_protocol") or "openai").strip().lower()
            if comp_vlm_proto not in {"openai", "anthropic"}:
                comp_vlm_proto = "openai"
            comp_vlm_raw_base = str(compiler_rt.get("vlm_base_url") or "").strip().rstrip("/")
            comp_vlm_eff_base = comp_vlm_raw_base or str(compiler_rt.get("base_url") or "").strip().rstrip("/")
            comp_vlm_key = str(compiler_rt.get("vlm_api_key") or "")
            comp_vlm_opt = bool(comp_vlm_eff_base and is_private_or_local_llm_url(comp_vlm_eff_base))
            has_vlm_api_key = bool(compiler_rt.get("has_vlm_api_key"))
            vlm_api_key_masked = str(compiler_rt.get("vlm_api_key_masked") or "")

            if out["llm_mode"] == "inherit":
                supports_vision = bool(compiler_rt.get("supports_vision", False))
                vlm_protocol = comp_vlm_proto
                vlm_base_url = comp_vlm_raw_base
                vlm_model = comp_vlm_model
                vlm_api_key = comp_vlm_key
                vlm_key_optional = comp_vlm_opt
                if supports_vision:
                    vlm_ready = bool(main_ready)
                    effective_vlm_base_url = main_base
                elif comp_vlm_model:
                    effective_vlm_base_url = comp_vlm_eff_base
                    vlm_ready = bool(comp_vlm_eff_base and comp_vlm_model and (comp_vlm_key or comp_vlm_opt))
                else:
                    env_vlm = None
                    if str(compiler_rt.get("vlm_mode") or "") == "env":
                        cand_env = HttpVLMProvider.from_env()
                        if cand_env is not None and self._is_env_vlm_allowed_for_enabled_vaults(cand_env.base_url):
                            env_vlm = cand_env
                    if env_vlm is not None:
                        vlm_ready = True
                        vlm_protocol = str(env_vlm.protocol or "openai")
                        vlm_model = str(env_vlm.model or "")
                        vlm_api_key = str(env_vlm.api_key or "")
                        effective_vlm_base_url = str(env_vlm.base_url or "").strip().rstrip("/")
                        vlm_key_optional = bool(effective_vlm_base_url and is_private_or_local_llm_url(effective_vlm_base_url))
                    else:
                        vlm_ready = False
                        effective_vlm_base_url = ""
            else:
                # llm_mode == "custom": NEVER inherit compiler_rt["supports_vision"]; only inherit independent HttpVLMProvider
                supports_vision = bool(acfg.get("supports_vision", False))
                if comp_vlm_model:
                    vlm_protocol = comp_vlm_proto
                    vlm_base_url = comp_vlm_raw_base
                    vlm_model = comp_vlm_model
                    vlm_api_key = comp_vlm_key
                    vlm_key_optional = comp_vlm_opt
                    vlm_ready = bool(comp_vlm_eff_base and comp_vlm_model and (comp_vlm_key or comp_vlm_opt))
                    effective_vlm_base_url = comp_vlm_eff_base
                else:
                    env_vlm = None
                    if str(compiler_rt.get("vlm_mode") or "") == "env":
                        cand_env = HttpVLMProvider.from_env()
                        if cand_env is not None and self._is_env_vlm_allowed_for_enabled_vaults(cand_env.base_url):
                            env_vlm = cand_env
                    if env_vlm is not None:
                        vlm_protocol = str(env_vlm.protocol or "openai")
                        vlm_base_url = str(env_vlm.base_url or "").strip().rstrip("/")
                        vlm_model = str(env_vlm.model or "")
                        vlm_api_key = str(env_vlm.api_key or "")
                        vlm_key_optional = bool(vlm_base_url and is_private_or_local_llm_url(vlm_base_url))
                        vlm_ready = True
                        effective_vlm_base_url = vlm_base_url
                    else:
                        vlm_protocol = "openai"
                        vlm_base_url = ""
                        vlm_model = ""
                        vlm_api_key = ""
                        vlm_key_optional = False
                        vlm_ready = bool(supports_vision and main_ready)
                        effective_vlm_base_url = main_base if supports_vision else ""

        out.update({
            "supports_vision": supports_vision,
            "vlm_mode": vlm_mode,
            "vlm_ready": bool(vlm_ready),
            "vlm_protocol": vlm_protocol,
            "vlm_base_url": vlm_base_url,
            "vlm_model": vlm_model,
            "vlm_api_key": vlm_api_key,
            "has_vlm_api_key": has_vlm_api_key,
            "vlm_api_key_masked": vlm_api_key_masked,
            "vlm_key_optional": vlm_key_optional,
            "effective_vlm_base_url": effective_vlm_base_url,
        })
        return out

    def update_assistant_llm_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Update dedicated Q&A model & VLM configuration (``mode='inherit'`` or ``mode='custom'``)."""
        if not isinstance(payload, dict):
            raise ValueError("配置格式错误")

        with self._lock:
            cur_data = self._load_console_data()
            cur_asst = cur_data.get("assistant") if isinstance(cur_data.get("assistant"), dict) else {}
            prev_llm = dict(cur_asst.get("llm")) if isinstance(cur_asst.get("llm"), dict) else {}

        raw_mode = payload.get("mode") if "mode" in payload else prev_llm.get("mode", "inherit")
        mode = str(raw_mode or "inherit").strip().lower()
        if mode not in {"inherit", "custom"}:
            raise ValueError("问答模型模式仅支持 inherit 或 custom")

        if "vlm_mode" in payload and payload.get("vlm_mode") is not None:
            vlm_mode = str(payload.get("vlm_mode") or "").strip().lower()
            if vlm_mode not in {"inherit_compiler", "reuse_main", "custom", "disabled"}:
                raise ValueError("问答 VLM 模式仅支持 inherit_compiler、reuse_main、custom 或 disabled")
        else:
            vlm_mode = str(prev_llm.get("vlm_mode") or "").strip().lower()
            if vlm_mode not in {"inherit_compiler", "reuse_main", "custom", "disabled"}:
                if payload.get("supports_vision") is True:
                    vlm_mode = "reuse_main"
                elif str(payload.get("vlm_model") or "").strip():
                    vlm_mode = "custom"
                else:
                    vlm_mode = "inherit_compiler"

        if "supports_vision" in payload and payload.get("supports_vision") is not None:
            supports_vision = bool(payload.get("supports_vision"))
        elif vlm_mode == "reuse_main":
            supports_vision = True
        elif vlm_mode == "disabled":
            supports_vision = False
        elif mode == "custom" and "mode" in payload and prev_llm.get("mode") != "custom":
            supports_vision = False
        else:
            supports_vision = bool(prev_llm.get("supports_vision", False))

        if vlm_mode == "reuse_main":
            supports_vision = True
        elif vlm_mode == "disabled":
            supports_vision = False

        vlm_protocol = str(
            payload.get("vlm_protocol") if "vlm_protocol" in payload else (prev_llm.get("vlm_protocol") or "openai")
        ).strip().lower()
        if vlm_protocol not in {"openai", "anthropic"}:
            raise ValueError("VLM 协议仅支持 openai 或 anthropic")

        raw_vlm_url = str(
            payload.get("vlm_base_url") if "vlm_base_url" in payload else (prev_llm.get("vlm_base_url") or "")
        ).strip()
        vlm_base_url = validate_llm_base_url(raw_vlm_url) if raw_vlm_url else ""

        vlm_model = str(
            payload.get("vlm_model") if "vlm_model" in payload else (prev_llm.get("vlm_model") or "")
        ).strip()

        asst_vlm_secret_upd: str | None = None
        if payload.get("clear_vlm_api_key"):
            asst_vlm_secret_upd = ""
        elif "vlm_api_key" in payload or "assistant_vlm_api_key" in payload:
            raw_vk = str(
                payload.get("vlm_api_key")
                if "vlm_api_key" in payload
                else payload.get("assistant_vlm_api_key") or ""
            ).strip()
            if raw_vk:
                asst_vlm_secret_upd = raw_vk

        vlm_fields = {
            "supports_vision": supports_vision,
            "vlm_mode": vlm_mode,
            "vlm_protocol": vlm_protocol,
            "vlm_base_url": vlm_base_url,
            "vlm_model": vlm_model,
        }

        asst_secret_upd: str | None = None
        if mode == "inherit":
            def _mut_inherit(tx: _StateTx) -> None:
                asst = dict(tx.console.get("assistant")) if isinstance(tx.console.get("assistant"), dict) else {}
                cur_llm = dict(asst.get("llm")) if isinstance(asst.get("llm"), dict) else {}
                cur_llm["mode"] = "inherit"
                cur_llm.update(vlm_fields)
                asst["llm"] = cur_llm
                tx.console["assistant"] = asst

            self._mutate_state(_mut_inherit)
            if payload.get("clear_api_key"):
                asst_secret_upd = ""
            if asst_secret_upd is not None or asst_vlm_secret_upd is not None:
                self._save_llm_secrets(
                    assistant_api_key=asst_secret_upd,
                    assistant_vlm_api_key=asst_vlm_secret_upd,
                )
            self._tool_support_cache.clear()
            return self.get_assistant_config()

        preset_map = {p["id"]: p for p in LLM_PROVIDER_PRESETS}
        provider = str(
            payload.get("provider") if "provider" in payload else (prev_llm.get("provider") or "custom")
        ).strip().lower()
        if provider not in preset_map:
            provider = "custom"
        preset = preset_map[provider]
        protocol = str(
            payload.get("protocol") if "protocol" in payload else (prev_llm.get("protocol") or preset["protocol"] or "openai")
        ).strip().lower()
        if protocol not in {"openai", "anthropic"}:
            raise ValueError("协议仅支持 openai 或 anthropic")
        raw_url = str(
            payload.get("base_url") if "base_url" in payload else (prev_llm.get("base_url") or preset["base_url"] or "")
        ).strip()
        if not raw_url:
            raise ValueError("请填写问答模型的接口地址 (base_url)")
        base_url = validate_llm_base_url(raw_url)
        model = str(
            payload.get("model") if "model" in payload else (prev_llm.get("model") or preset["model"] or "")
        ).strip()
        if not model:
            raise ValueError("请填写问答模型的模型名称 (model)")
        max_tokens = max(
            256,
            min(16384, int(payload.get("max_tokens") if payload.get("max_tokens") is not None else (prev_llm.get("max_tokens") or 4096))),
        )
        disable_thinking = bool(
            payload["disable_thinking"]
            if "disable_thinking" in payload
            else prev_llm.get("disable_thinking", provider == "local")
        )

        if payload.get("clear_api_key"):
            asst_secret_upd = ""
        elif "api_key" in payload:
            raw_k = str(payload.get("api_key") or "").strip()
            if raw_k:
                asst_secret_upd = raw_k

        def _mut_custom(tx: _StateTx) -> None:
            asst = dict(tx.console.get("assistant")) if isinstance(tx.console.get("assistant"), dict) else {}
            asst["llm"] = {
                "mode": "custom",
                "provider": provider,
                "protocol": protocol,
                "base_url": base_url,
                "model": model,
                "max_tokens": max_tokens,
                "disable_thinking": disable_thinking,
                **vlm_fields,
            }
            tx.console["assistant"] = asst

        self._mutate_state(_mut_custom)
        if asst_secret_upd is not None or asst_vlm_secret_upd is not None:
            self._save_llm_secrets(
                assistant_api_key=asst_secret_upd,
                assistant_vlm_api_key=asst_vlm_secret_upd,
            )
        self._tool_support_cache.clear()
        return self.get_assistant_config()

    def get_llm_compiler_status(self) -> dict[str, Any]:
        rt = self._resolve_llm_runtime()
        rt.pop("api_key", None)
        rt.pop("vlm_api_key", None)
        rt["presets"] = LLM_PROVIDER_PRESETS
        rt["tls"] = describe_trust_store()
        return rt

    def save_llm_compiler_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        preset_map = {p["id"]: p for p in LLM_PROVIDER_PRESETS}
        prev_base_url_box: list[str] = []
        saved_base_url_box: list[str] = []
        with self._lock:
            def _mut(tx: _StateTx) -> None:
                data = tx.console
                prev = data.get("llm_compiler") if isinstance(data.get("llm_compiler"), dict) else {}
                prev_provider = str(prev.get("provider") or "deepseek").strip().lower()
                if prev_provider not in preset_map:
                    prev_provider = "custom"
                prev_preset = preset_map[prev_provider]
                prev_base_url = str(
                    prev.get("base_url") or prev_preset["base_url"] or "https://api.deepseek.com/v1"
                ).strip().rstrip("/")
                prev_base_url_box.append(prev_base_url)
                provider = str(payload.get("provider") or prev.get("provider") or "deepseek").strip().lower()
                if provider not in preset_map:
                    provider = "custom"
                preset = preset_map[provider]
                protocol = str(payload.get("protocol") or preset["protocol"] or prev.get("protocol") or "openai").strip().lower()
                if protocol not in {"openai", "anthropic"}:
                    protocol = "openai"
                base_url = str(
                    payload.get("base_url") if "base_url" in payload else (prev.get("base_url") or preset["base_url"])
                ).strip().rstrip("/")
                model = str(
                    payload.get("model") if "model" in payload else (prev.get("model") or preset["model"])
                ).strip()
                auto_compile = bool(
                    payload["auto_compile_on_sync"]
                    if "auto_compile_on_sync" in payload
                    else prev.get("auto_compile_on_sync", False)
                )
                if "max_items_per_run" in payload and payload.get("max_items_per_run") is not None:
                    max_items = max(0, min(10000, int(payload["max_items_per_run"])))
                    max_items_explicit = True
                elif prev.get("max_items_per_run") is not None:
                    prev_max = int(prev["max_items_per_run"])
                    max_items_explicit = bool(prev.get("max_items_explicit"))
                    max_items = 0 if (prev_max == 15 and not max_items_explicit) else max(0, min(10000, prev_max))
                else:
                    max_items = 0
                    max_items_explicit = False
                workers = max(1, min(16, int(payload.get("workers") or prev.get("workers") or 4)))
                max_tokens = max(256, min(16384, int(payload.get("max_tokens") or prev.get("max_tokens") or 4096)))
                disable_thinking = bool(
                    payload["disable_thinking"]
                    if "disable_thinking" in payload
                    else prev.get("disable_thinking", provider == "local")
                )
                skip_csv = (
                    bool(payload["skip_csv"])
                    if "skip_csv" in payload
                    else (prev["skip_csv"] if isinstance(prev.get("skip_csv"), bool) else True)
                )
                project_rollup = (
                    bool(payload["project_rollup"])
                    if "project_rollup" in payload
                    else (prev["project_rollup"] if isinstance(prev.get("project_rollup"), bool) else True)
                )
                supports_vision = bool(
                    payload["supports_vision"]
                    if "supports_vision" in payload
                    else prev.get("supports_vision", False)
                )
                vlm_protocol = str(
                    payload.get("vlm_protocol")
                    if "vlm_protocol" in payload
                    else (prev.get("vlm_protocol") or "openai")
                ).strip().lower()
                if vlm_protocol not in {"openai", "anthropic"}:
                    vlm_protocol = "openai"
                vlm_base_url = str(
                    payload.get("vlm_base_url")
                    if "vlm_base_url" in payload
                    else (prev.get("vlm_base_url") or "")
                ).strip().rstrip("/")
                if vlm_base_url:
                    vlm_base_url = validate_llm_base_url(vlm_base_url)
                vlm_model = str(
                    payload.get("vlm_model")
                    if "vlm_model" in payload
                    else (prev.get("vlm_model") or "")
                ).strip()
                ocr_http_url = str(
                    payload.get("ocr_http_url")
                    if "ocr_http_url" in payload
                    else (prev.get("ocr_http_url") or "")
                ).strip().rstrip("/")
                if ocr_http_url:
                    ocr_http_url = validate_service_base_url(
                        ocr_http_url,
                        allow_hosts_env="WCTX_ALLOWED_OCR_HOSTS",
                        allow_insecure_lan_http=True,
                        allow_insecure_http=False,
                    )
                ocr_cmd = str(
                    payload.get("ocr_cmd")
                    if "ocr_cmd" in payload
                    else (prev.get("ocr_cmd") or "")
                ).strip()
                asr_cmd = str(
                    payload.get("asr_cmd")
                    if "asr_cmd" in payload
                    else (prev.get("asr_cmd") or "")
                ).strip()

                data["llm_compiler"] = {
                    "provider": provider,
                    "protocol": protocol,
                    "base_url": base_url,
                    "model": model,
                    "auto_compile_on_sync": auto_compile,
                    "max_items_per_run": max_items,
                    "max_items_explicit": max_items_explicit,
                    "workers": workers,
                    "max_tokens": max_tokens,
                    "disable_thinking": disable_thinking,
                    "skip_csv": skip_csv,
                    "project_rollup": project_rollup,
                    "supports_vision": supports_vision,
                    "vlm_protocol": vlm_protocol,
                    "vlm_base_url": vlm_base_url,
                    "vlm_model": vlm_model,
                    "ocr_http_url": ocr_http_url,
                    "ocr_cmd": ocr_cmd,
                    "asr_cmd": asr_cmd,
                    "updated_at": _now_iso(),
                }
                saved_base_url_box.append(base_url)

            self._mutate_state(_mut)
            self._compile_plan_cache.clear()
            self._unsynced_cache.clear()
            self._tool_support_cache.clear()

            main_secret_upd: str | None = None
            main_secret_url_upd: str | None = None
            if payload.get("clear_api_key"):
                main_secret_upd = ""
                main_secret_url_upd = ""
            elif "api_key" in payload and str(payload.get("api_key") or "").strip():
                main_secret_upd = str(payload["api_key"]).strip()
                main_secret_url_upd = saved_base_url_box[-1] if saved_base_url_box else ""
            else:
                prev_url = prev_base_url_box[-1] if prev_base_url_box else ""
                new_url = saved_base_url_box[-1] if saved_base_url_box else ""
                if prev_url and new_url and url_origin(prev_url) != url_origin(new_url):
                    cur_secrets = self._load_llm_secrets()
                    if cur_secrets["api_key"] and not cur_secrets["api_key_base_url"]:
                        main_secret_url_upd = prev_url

            vlm_secret_upd: str | None = None
            if payload.get("clear_vlm_api_key"):
                vlm_secret_upd = ""
            elif "vlm_api_key" in payload and str(payload.get("vlm_api_key") or "").strip():
                vlm_secret_upd = str(payload["vlm_api_key"]).strip()

            if main_secret_upd is not None or main_secret_url_upd is not None or vlm_secret_upd is not None:
                self._save_llm_secrets(
                    api_key=main_secret_upd,
                    api_key_base_url=main_secret_url_upd,
                    vlm_api_key=vlm_secret_upd,
                )

        rt_after = self._resolve_llm_runtime()
        if rt_after.get("ready") or rt_after.get("vlm_ready") or rt_after.get("ocr_ready"):
            for v in self._load_console_data().get("vaults") or []:
                if isinstance(v, dict) and v.get("kind") != "remote" and v.get("id"):
                    vid_i = str(v["id"])
                    if rt_after.get("ready"):
                        self.maybe_auto_generate_domain_profile_async(vid_i, reason="llm_configured")
                    if rt_after.get("vlm_ready") or rt_after.get("ocr_ready"):
                        self._enrichment_scheduler.notify_vault(vid_i)

        return self.get_llm_compiler_status()

    def _on_enrichment_reindexed(self, vault_id: str, vpath: Path) -> None:
        self.gateway.upsert_vault(vault_id, vpath)
        with self._lock:
            self._compile_plan_cache.pop(vault_id, None)
            self._unsynced_cache.pop(vault_id, None)
        with self._job_lock:
            if self._closed:
                return
        try:
            rt = self._resolve_llm_runtime()
            if not (rt.get("ready") and rt.get("auto_compile_on_sync")):
                return
            cfg = VaultConfig.load(vpath, strict=True)
            if cfg.redaction_state in _PRIVACY_ACTIVE_REDACTION_STATES:
                return
            assert_vault_llm_allowed(
                cfg,
                str(rt.get("base_url") or ""),
                vault_id=vault_id,
                config_dir=self.config_dir,
            )
            eff_skip_csv, eff_rollup = self._effective_compile_flags(cfg, rt)
            plan = plan_compilation(vpath, skip_csv=eff_skip_csv, project_rollup=eff_rollup)
            if plan.get("uncompiled_sources") or plan.get("stale_pages"):
                self.start_compile_job(vault_id, trigger="enrichment")
        except (PermissionError, ConflictError):
            return
        except Exception:
            return

    def _trigger_startup_profile_backfill(self, vault_ids: list[str]) -> None:
        if not vault_ids:
            return
        rt = self._resolve_llm_runtime()
        if not rt.get("ready"):
            return
        for vid in vault_ids:
            self.maybe_auto_generate_domain_profile_async(vid, reason="startup_backfill")

    def maybe_auto_generate_domain_profile_async(
        self,
        vault_id: str,
        *,
        reason: str = "",
        force: bool = False,
        caller: Any | None = None,
    ) -> bool:
        """Spawn a coalesced background AI domain-profile synthesis task if needed and permitted."""
        try:
            vpath = self.get_vault_path(vault_id)
        except Exception:
            return False
        if not vpath.is_dir():
            return False
        rt = self._resolve_llm_runtime()
        if caller is None and not rt.get("ready"):
            return False
        try:
            cfg = VaultConfig.load(vpath)
        except Exception:
            return False
        if cfg.redaction_state in _PRIVACY_ACTIVE_REDACTION_STATES:
            return False
        try:
            if caller is None:
                assert_vault_llm_allowed(cfg, str(rt.get("base_url") or ""), vault_id=vault_id, config_dir=self.config_dir)
            elif resolve_vault_llm_egress(cfg.llm_egress, vault_sensitive=bool(cfg.sensitive)) == "forbid":
                return False
        except PermissionError:
            return False
        need, _ = should_refresh_domain_profile(cfg, force=force)
        if not need:
            return False
        with self._job_lock:
            if vault_id in self._profile_gen_inflight:
                return False
            self._profile_gen_inflight.add(vault_id)

        def _worker() -> None:
            try:
                generate_domain_profile(vpath, llm_cfg=rt, caller=caller, force=force)
            except Exception:
                pass
            finally:
                with self._job_lock:
                    self._profile_gen_inflight.discard(vault_id)

        threading.Thread(
            target=_worker,
            name=f"wctx-profile-{vault_id}",
            daemon=True,
        ).start()
        return True

    def save_vault_domain_profile(self, vault_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Manually update, unlock for AI auto-maintenance, or force-regenerate a vault's domain profile."""
        vpath = self.get_vault_path(vault_id)
        action = str(payload.get("action") or "save").strip().lower()
        if action == "generate":
            rt = self._resolve_llm_runtime()
            if not rt.get("ready"):
                raise ValueError("尚未配置可用的整理模型（LLM），无法自动生成领域画像")
            res = generate_domain_profile(vpath, llm_cfg=rt, force=True)
            return {
                "vault_id": vault_id,
                "action": "generate",
                "domain_profile": res.get("profile") or {},
            }
        cfg = VaultConfig.load(vpath)
        if action == "unlock":
            cur = dict(cfg.domain_profile or {})
            if cur:
                cur["locked"] = False
                cur["source"] = "auto"
                saved = save_domain_profile(vpath, cur)
            else:
                saved = {}
            return {"vault_id": vault_id, "action": "unlock", "domain_profile": saved}

        prev = dict(cfg.domain_profile or {})
        manual_doc = normalize_domain_profile({
            "domain": payload.get("domain") or "",
            "entity_hints": payload.get("entity_hints") or [],
            "query_tips": payload.get("query_tips") or "",
            "source": "manual",
            "locked": True,
            "fingerprint": prev.get("fingerprint") or "",
            "top_dirs_at_gen": prev.get("top_dirs_at_gen") or [],
            "doc_count_at_gen": prev.get("doc_count_at_gen") or 0,
            "wiki_count_at_gen": prev.get("wiki_count_at_gen") or 0,
            "updated_at": _now_iso(),
        })
        saved = save_domain_profile(vpath, manual_doc)
        return {"vault_id": vault_id, "action": "save", "domain_profile": saved}

    def _effective_compile_flags(self, cfg: VaultConfig, rt: dict[str, Any] | None = None) -> tuple[bool, bool]:
        """Resolve per-vault `(skip_csv, project_rollup)` honoring explicit `vault.json` overrides."""
        rt_eff = rt if rt is not None else self._resolve_llm_runtime()
        eff_skip_csv = cfg.compile_skip_csv if cfg.compile_skip_csv_explicit else bool(rt_eff.get("skip_csv", True))
        eff_rollup = (
            cfg.compile_project_rollup
            if cfg.compile_project_rollup_explicit
            else bool(rt_eff.get("project_rollup", True))
        )
        return eff_skip_csv, eff_rollup

    def test_llm_compiler(self, override: dict[str, Any] | None = None) -> dict[str, Any]:
        rt = self._resolve_llm_runtime()
        ov = override or {}
        eff_key = str(ov.get("api_key") or "").strip() or rt["api_key"]
        eff_url = str(ov.get("base_url") or "").strip().rstrip("/") or rt["base_url"]
        eff_model = str(ov.get("model") or "").strip() or rt["model"]
        eff_proto = str(ov.get("protocol") or "").strip().lower() or rt["protocol"]
        eff_provider = str(ov.get("provider") or rt["provider"]).strip().lower()
        eff_disable_thinking = bool(
            ov["disable_thinking"] if "disable_thinking" in ov else rt.get("disable_thinking", False)
        )
        key_optional = (eff_provider == "local") or is_private_or_local_llm_url(eff_url)
        if not eff_key and not key_optional:
            raise ValueError("请先填写大模型访问令牌 (API Key)")
        res = test_llm_connection(
            model=eff_model,
            base_url=eff_url,
            api_key=eff_key,
            protocol=eff_proto,
            timeout_sec=20,
            disable_thinking=eff_disable_thinking,
        )
        if bool(ov.get("probe_tools")):
            eff_resolved_key = resolve_llm_api_key(eff_url, explicit_key=eff_key or None, protocol=eff_proto)
            if eff_proto == "anthropic":
                res["tool_support"] = probe_anthropic_tool_support(
                    base_url=eff_url,
                    api_key=eff_resolved_key,
                    model=eff_model,
                    timeout=20.0,
                )
            else:
                res["tool_support"] = probe_openai_tool_support(
                    base_url=eff_url,
                    api_key=eff_resolved_key,
                    model=eff_model,
                    disable_thinking=eff_disable_thinking,
                    timeout=20.0,
                )
        return res

    # -- Embedded LAN Sharing Gateway (Computer A) -------------------------- #

    def get_lan_gateway_status(self) -> dict[str, Any]:
        with self._lock:
            data = self._load_console_data()
            lan_cfg = data.get("lan_gateway") if isinstance(data.get("lan_gateway"), dict) else {}
            srv = self._lan_server
            local_count = len(self.gateway.services)
            has_tokens = self.token_registry.has_any_token
            tok_doc = self._load_tokens_doc()
            active_tok_count = len(
                [
                    t
                    for t in (tok_doc.get("tokens") or [])
                    if isinstance(t, dict)
                    and not t.get("disabled")
                    and not is_token_expired(t.get("expires_at"))
                ]
            )
            conflict_msg = self._lan_conflict

        cfg_host = str(lan_cfg.get("host") or "0.0.0.0")
        cfg_port = int(lan_cfg.get("port") or 8090)

        if srv is not None:
            bind_host, actual_port = srv.server_address[0], srv.server_address[1]
            running = True
            mode = "embedded"
        else:
            bind_host, actual_port = cfg_host, cfg_port
            ext_up = False
            try:
                with socket.create_connection(("127.0.0.1", actual_port), timeout=0.2):
                    ext_up = True
            except OSError:
                ext_up = False
            running = ext_up
            mode = "external" if ext_up else "stopped"

        ip_entries = detect_host_ip_entries()
        lan_ips = [e["ip"] for e in ip_entries]
        lan_urls = [f"http://{ip}:{actual_port}" for ip in lan_ips]
        endpoint_candidates = [
            {
                "url": f"http://{e['ip']}:{actual_port}",
                "ip": e["ip"],
                "kind": e["kind"],
                "label": e["label"],
                "iface": e["iface"],
            }
            for e in ip_entries
        ]
        recommended_url = lan_urls[0] if lan_urls else f"http://127.0.0.1:{actual_port}"
        return {
            "running": running,
            "mode": mode,
            "bind_host": str(bind_host),
            "port": int(actual_port),
            "lan_ips": lan_ips,
            "lan_urls": lan_urls,
            "endpoint_candidates": endpoint_candidates,
            "recommended_url": recommended_url,
            "has_tokens": has_tokens,
            "active_token_count": active_tok_count,
            "local_vault_count": local_count,
            "port_conflict": conflict_msg,
            "instance_id": self.instance_id,
            "fp": self.fp,
        }

    def start_lan_gateway(
        self,
        *,
        host: str = "0.0.0.0",
        port: int = 8090,
        persist: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            if self._lan_server is not None:
                cur_h, cur_p = self._lan_server.server_address[0], self._lan_server.server_address[1]
                if port == 0 or (cur_h == host and cur_p == port):
                    return self.get_lan_gateway_status()
                self._shutdown_lan_server()

            try:
                srv = create_http_server(self.gateway, host=host, port=port, allow_zero_tokens=True)  # type: ignore[assignment]
            except OSError as exc:
                self._lan_conflict = f"端口 {port} 已被占用 ({exc})，请停止外部网关或切换端口"
                raise ValueError(self._lan_conflict) from exc

            self._lan_conflict = ""
            actual_port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True, name="wctx-lan-gateway")
            t.start()
            self._lan_server = srv  # type: ignore[assignment]

            if self._udp_responder is None:
                self._udp_responder = LanDiscoveryResponder(
                    instance_id=self.instance_id,
                    fp=self.fp,
                    host_label=socket.gethostname(),
                    get_gateway_port=lambda: self._lan_server.server_address[1] if self._lan_server else None,
                    get_capabilities=lambda: ["context"],
                )
                self._udp_responder.start()

            if persist:
                def _save_gw(tx: _StateTx) -> None:
                    tx.console["lan_gateway"] = {"enabled": True, "host": host, "port": int(actual_port)}

                self._mutate_state(_save_gw)

        return self.get_lan_gateway_status()

    def stop_lan_gateway(self) -> dict[str, Any]:
        self._shutdown_lan_server()
        with self._lock:
            self._lan_conflict = ""

            def _stop_gw(tx: _StateTx) -> None:
                prev = tx.console.get("lan_gateway") if isinstance(tx.console.get("lan_gateway"), dict) else {}
                tx.console["lan_gateway"] = {
                    "enabled": False,
                    "host": str(prev.get("host") or "0.0.0.0"),
                    "port": int(prev.get("port") or 8090),
                }

            self._mutate_state(_stop_gw)
        return self.get_lan_gateway_status()

    # -- Vault Inspection & Lifecycle (Local + Remote) ---------------------- #

    def _get_vault_storage_bytes(
        self,
        vid: str,
        cfg: VaultConfig,
        generation_id: str,
        st: dict[str, Any] | None = None,
    ) -> dict[str, int]:
        if st is not None:
            sb = int(st.get("source_bytes") or 0)
            wb = int(st.get("workspace_bytes") or 0)
            if sb > 0 or wb > 0:
                return {"source_bytes": sb, "workspace_bytes": wb}
        now_m = time.monotonic()
        with self._lock:
            cached = self._storage_bytes_cache.get(vid)
            if cached is not None and cached[0] == generation_id and (now_m - cached[1]) < 30.0:
                return dict(cached[2])
        computed = compute_vault_storage_bytes(cfg)
        with self._lock:
            self._storage_bytes_cache[vid] = (generation_id, now_m, dict(computed))
        return computed

    def list_vaults_detailed(
        self,
        *,
        refresh_remote: bool = False,
        skip_remote_probe: bool = False,
    ) -> list[dict[str, Any]]:
        with self._lock:
            cdata = self._load_console_data()
            rows = list(cdata.get("vaults") or [])
            watched_set = {str(x) for x in (cdata.get("watched_vaults") or []) if str(x).strip()}
            rem_doc = self._load_remotes_doc()
            creds = dict(rem_doc.get("credentials") or {})
            rem_nodes = dict(rem_doc.get("nodes") or {}) if isinstance(rem_doc.get("nodes"), dict) else {}

        # Collect unique remote (gateway_url, token) pairs and probe concurrently OUTSIDE lock with 15s TTL cache
        now_m = time.monotonic()
        pending_probes: dict[tuple[str, str], str] = {}
        probe_cache: dict[tuple[str, str], tuple[dict[str, Any] | None, str]] = {}
        for item in rows:
            if not isinstance(item, dict) or item.get("kind") != "remote":
                continue
            if bool(item.get("disconnected")):
                continue
            vid = str(item.get("id") or "").strip()
            gw = str(item.get("gateway_url") or "").strip().rstrip("/")
            tok = str((creds.get(vid) or {}).get("token") or "").strip()
            key = (gw, tok)
            if not gw or key in probe_cache or key in pending_probes:
                continue
            if not tok:
                probe_cache[key] = (None, "未配置访问令牌")
                continue
            cached = self._remote_probe_cache.get(key)
            if not refresh_remote and cached is not None and (now_m - cached[0]) < self.REMOTE_PROBE_TTL_SEC:
                probe_cache[key] = (cached[1], cached[2])
            elif not skip_remote_probe:
                pending_probes[key] = tok

        if pending_probes:
            def _do_probe(k: tuple[str, str]) -> tuple[tuple[str, str], dict[str, Any] | None, str]:
                gw_u, tok_u = k
                try:
                    return k, probe_remote_gateway(gw_u, tok_u, timeout=1.2), ""
                except Exception as exc:
                    return k, None, str(exc)

            with ThreadPoolExecutor(max_workers=min(4, len(pending_probes))) as pool:
                for k, res_p, err_s in pool.map(_do_probe, list(pending_probes.keys())):
                    probe_cache[k] = (res_p, err_s)
                    self._remote_probe_cache[k] = (time.monotonic(), res_p, err_s)

            try:
                sync_res = self.sync_remote_gateways(pre_probed=probe_cache, sync_clients=True)
                if sync_res.get("added") or sync_res.get("revoked") or sync_res.get("restored"):
                    with self._lock:
                        cdata = self._load_console_data()
                        rows = list(cdata.get("vaults") or [])
                        watched_set = {str(x) for x in (cdata.get("watched_vaults") or []) if str(x).strip()}
                        creds = dict(self._load_remotes_doc().get("credentials") or {})
            except Exception:
                pass

        rt_once = self._resolve_llm_runtime()
        out: list[dict[str, Any]] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            vid = str(item.get("id") or "").strip()
            if not vid:
                continue

            if item.get("kind") == "remote":
                gw = str(item.get("gateway_url") or "").strip().rstrip("/")
                rvid = str(item.get("remote_vault_id") or vid).strip()
                tok = str((creds.get(vid) or {}).get("token") or "").strip()
                is_disconnected = bool(item.get("disconnected"))
                disconnected_at = str(item.get("disconnected_at") or "") if is_disconnected else ""
                is_access_revoked = (not is_disconnected) and bool(item.get("access_revoked"))
                access_revoked_at = str(item.get("access_revoked_at") or "") if is_access_revoked else ""
                access_revoked_reason = str(item.get("access_revoked_reason") or "") if is_access_revoked else ""
                probe_pending = False
                matched_remote: dict[str, Any] | None = None
                if is_disconnected:
                    probed, err_msg = None, ""
                    ready = False
                else:
                    if not gw:
                        probed, err_msg = None, "未指定网关地址"
                    elif (gw, tok) in probe_cache:
                        probed, err_msg = probe_cache[(gw, tok)]
                    elif skip_remote_probe:
                        probed, err_msg = None, ""
                        probe_pending = not is_access_revoked
                    else:
                        probed, err_msg = None, "未指定网关地址"
                    if probed is not None:
                        matched_remote = next(
                            (rv for rv in probed.get("vaults", []) if rv.get("remote_vault_id") == rvid),
                            None,
                        )
                        if matched_remote is None and not err_msg:
                            err_msg = f"远端网关未授权或不存在知识库 '{rvid}'"
                    if is_access_revoked:
                        ready = False
                        probe_pending = False
                        err_msg = access_revoked_reason or err_msg or f"服务端已收回知识库 '{rvid}' 的访问权限"
                    else:
                        ready = matched_remote is not None
                created_at = _resolve_vault_created_at(item)
                rem_gen_id = str((matched_remote or {}).get("generation_id") or "")
                rem_updated = _resolve_vault_updated_at(
                    (matched_remote or {}).get("generated_at"),
                    item.get("cached_generated_at"),
                ) or _timestamp_from_generation_id(rem_gen_id)
                inst_id = str(item.get("instance_id") or "").strip()
                out.append({
                    "id": vid,
                    "kind": "remote",
                    "storage_mode": "remote",
                    "capabilities": _vault_capabilities("remote"),
                    "remote_vault_id": rvid,
                    "gateway_url": gw,
                    "mcp_url": f"{gw}/mcp/{rvid}" if gw else "",
                    "path": f"{gw}/mcp/{rvid}" if gw else "",
                    "token_masked": _mask_token(tok),
                    "has_token": bool(tok),
                    "remote_uid": str((probed or {}).get("uid") or item.get("remote_uid") or ""),
                    "remote_groups": list((probed or {}).get("groups") or item.get("remote_groups") or []),
                    "instance_id": inst_id,
                    "remote_host": _resolve_remote_host(inst_id, gw, rem_nodes),
                    "name": str((matched_remote or {}).get("name") or item.get("name") or rvid),
                    "layout": str((matched_remote or {}).get("layout") or item.get("layout") or "zh"),
                    "added_at": created_at,
                    "created_at": created_at,
                    "generated_at": rem_updated,
                    "updated_at": rem_updated,
                    "exists": True,
                    "ready": ready,
                    "disconnected": is_disconnected,
                    "disconnected_at": disconnected_at,
                    "access_revoked": is_access_revoked,
                    "access_revoked_at": access_revoked_at,
                    "access_revoked_reason": access_revoked_reason,
                    "probe_pending": probe_pending,
                    "online_error": "" if (ready or probe_pending or is_disconnected) else err_msg,
                    "generation_id": rem_gen_id,
                    "docs": int((matched_remote or {}).get("docs") if matched_remote else (item.get("cached_docs") or 0)),
                    "source_bytes": int((matched_remote or {}).get("source_bytes") or 0),
                    "workspace_bytes": int((matched_remote or {}).get("workspace_bytes") or 0),
                    "sections": int((matched_remote or {}).get("sections") if matched_remote else (item.get("cached_sections") or 0)),
                    "wiki_docs": 0,
                    "active_memory_notes": 0,
                    "watching": False,
                    "source_prefixes": [],
                    "sensitive": bool((matched_remote or {}).get("sensitive") if matched_remote else (item.get("cached_sensitive") is True)),
                    "llm_egress": resolve_effective_llm_egress(
                        str((matched_remote or {}).get("llm_egress") if matched_remote else (item.get("cached_llm_egress") or "")),
                        vault_sensitive=bool((matched_remote or {}).get("sensitive") if matched_remote else (item.get("cached_sensitive") is True)),
                    ),
                    "domain_profile": dict((matched_remote or {}).get("domain_profile") or item.get("cached_domain_profile") or {}),
                    "manual_description": str(item.get("manual_description") or ""),
                })
                continue

            raw_p = str(item.get("path") or "").strip()
            fallback_name = str(item.get("name") or "").strip() or (Path(raw_p).name if raw_p else vid)
            with self._lock:
                is_hydrating = vid in self._hydrating_vaults
                access_err = self._vault_access_errors.get(vid, "")

            if is_hydrating:
                created_at = _resolve_vault_created_at(item)
                out.append({
                    "id": vid,
                    "kind": "local",
                    "capabilities": _vault_capabilities("local"),
                    "watching": vid in watched_set,
                    "path": raw_p,
                    "added_at": created_at,
                    "created_at": created_at,
                    "updated_at": "",
                    "exists": True,
                    "hydrating": True,
                    "ready": False,
                    "name": fallback_name,
                    "layout": "zh",
                    "online_error": "正在加载知识库目录（若系统弹出文件夹访问授权提示，请点击“允许”）...",
                    "generation_id": "",
                    "docs": 0,
                    "sections": 0,
                    "wiki_docs": 0,
                    "active_memory_notes": 0,
                    "source_prefixes": [],
                    "folder_tree": [],
                })
                continue

            if access_err:
                created_at = _resolve_vault_created_at(item)
                out.append({
                    "id": vid,
                    "kind": "local",
                    "capabilities": _vault_capabilities("local"),
                    "watching": vid in watched_set,
                    "path": raw_p,
                    "added_at": created_at,
                    "created_at": created_at,
                    "updated_at": "",
                    "exists": True,
                    "ready": False,
                    "name": fallback_name,
                    "layout": "zh",
                    "online_error": access_err,
                    "generation_id": "",
                    "docs": 0,
                    "sections": 0,
                    "wiki_docs": 0,
                    "active_memory_notes": 0,
                    "source_prefixes": [],
                    "folder_tree": [],
                })
                continue

            try:
                vpath = Path(raw_p).expanduser().resolve() if raw_p else (self.config_dir / "__missing__")
                dir_exists = vpath.is_dir()
            except PermissionError:
                err_txt = "无文件夹访问权限（请在 系统设置 -> 隐私与安全性 -> 文件与文件夹 中允许 wiki-context）"
                self._vault_access_errors[vid] = err_txt
                created_at = _resolve_vault_created_at(item)
                out.append({
                    "id": vid,
                    "kind": "local",
                    "capabilities": _vault_capabilities("local"),
                    "watching": vid in watched_set,
                    "path": raw_p,
                    "added_at": created_at,
                    "created_at": created_at,
                    "updated_at": "",
                    "exists": True,
                    "ready": False,
                    "name": fallback_name,
                    "layout": "zh",
                    "online_error": err_txt,
                    "generation_id": "",
                    "docs": 0,
                    "sections": 0,
                    "wiki_docs": 0,
                    "active_memory_notes": 0,
                    "source_prefixes": [],
                    "folder_tree": [],
                })
                continue

            created_at = _resolve_vault_created_at(item, vpath if dir_exists else None)
            entry: dict[str, Any] = {
                "id": vid,
                "kind": "local",
                "capabilities": _vault_capabilities("local"),
                "watching": vid in watched_set,
                "path": str(vpath),
                "added_at": created_at,
                "created_at": created_at,
                "updated_at": "",
                "exists": dir_exists,
            }
            if not dir_exists:
                entry.update({"name": fallback_name, "layout": "en", "ready": False, "docs": 0, "sections": 0, "wiki_docs": 0, "active_memory_notes": 0})
                out.append(entry)
                continue

            try:
                cfg = VaultConfig.load(vpath)
            except PermissionError:
                entry.update({
                    "name": fallback_name,
                    "layout": "zh",
                    "ready": False,
                    "online_error": "无文件夹访问权限（请在 系统设置 -> 隐私与安全性 -> 文件与文件夹 中允许 wiki-context）",
                    "docs": 0,
                    "sections": 0,
                    "wiki_docs": 0,
                    "active_memory_notes": 0,
                })
                out.append(entry)
                continue
            entry["name"] = cfg.name
            entry["layout"] = cfg.layout
            entry["storage_mode"] = cfg.storage_mode
            entry["sensitive"] = is_private_vault(cfg, vault_id=vid, config_dir=self.config_dir)
            entry["llm_egress"] = str(cfg.llm_egress or "")
            entry["redaction_state"] = str(cfg.redaction_state or "idle")
            entry["redaction_epoch"] = int(cfg.redaction_epoch)
            entry["workspace_path"] = str(vpath)
            entry["sources_path"] = str(cfg.sources_root)
            entry["source_available"] = cfg.sources_root.is_dir()
            entry["source_mounts"] = [
                {"name": mname, "path": str(mpath), "available": mpath.is_dir()}
                for mname, mpath in cfg.source_mounts
            ]
            entry["sources_dir"] = cfg.sources_dir
            entry["wiki_dir"] = cfg.wiki_dir
            entry["notes_dir"] = cfg.notes_dir
            entry["domain_profile"] = cfg.domain_profile
            if cfg.sources_path is not None and not cfg.sources_root.is_dir():
                entry["online_error"] = (
                    f"原始文档目录暂不可访问或已移动：{cfg.sources_root}（历史索引仍可查询，可使用“重定位源目录”恢复同步）"
                )

            # Source subdirectories & 2-level visual folder tree for graphical ACL editor
            subdirs: list[str] = [f"{cfg.sources_dir}/**"]
            folder_tree: list[dict[str, Any]] = []
            if cfg.sources_root.is_dir():
                try:
                    for child in sorted(cfg.sources_root.iterdir(), key=lambda p: p.name.lower()):
                        if not child.is_dir() or child.name.startswith("."):
                            continue
                        c_prefix = f"{cfg.sources_dir}/{child.name}/**"
                        subdirs.append(c_prefix)
                        sub_nodes: list[dict[str, Any]] = []
                        try:
                            for sub in sorted(child.iterdir(), key=lambda p: p.name.lower()):
                                if sub.is_dir() and not sub.name.startswith("."):
                                    sub_p = f"{cfg.sources_dir}/{child.name}/{sub.name}/**"
                                    subdirs.append(sub_p)
                                    sub_nodes.append({
                                        "name": sub.name,
                                        "prefix": sub_p,
                                    })
                        except PermissionError:
                            pass
                        folder_tree.append({
                            "name": child.name,
                            "prefix": c_prefix,
                            "children": sub_nodes,
                        })
                except PermissionError:
                    pass
            for mname, mpath in cfg.source_mounts:
                c_prefix = f"{cfg.sources_dir}/{mname}/**"
                subdirs.append(c_prefix)
                sub_nodes = []
                m_avail = mpath.is_dir()
                if m_avail:
                    try:
                        for sub in sorted(mpath.iterdir(), key=lambda p: p.name.lower()):
                            if sub.is_dir() and not sub.name.startswith("."):
                                sub_p = f"{cfg.sources_dir}/{mname}/{sub.name}/**"
                                subdirs.append(sub_p)
                                sub_nodes.append({
                                    "name": sub.name,
                                    "prefix": sub_p,
                                })
                    except PermissionError:
                        pass
                folder_tree.append({
                    "name": mname,
                    "prefix": c_prefix,
                    "mounted": True,
                    "mount_path": str(mpath),
                    "available": m_avail,
                    "children": sub_nodes,
                })
            entry["source_prefixes"] = subdirs
            entry["folder_tree"] = folder_tree
            if item.get("source_type"):
                entry["source_type"] = str(item.get("source_type"))
            if item.get("ima_kb_id"):
                entry["ima_kb_id"] = str(item.get("ima_kb_id"))
            if item.get("ima_last_synced_at"):
                entry["ima_last_synced_at"] = str(item.get("ima_last_synced_at"))
            if item.get("source_type") == "ima":
                ima_state_file = vpath / ".ima_sync_state.json"
                if ima_state_file.is_file():
                    try:
                        ist = json.loads(ima_state_file.read_text(encoding="utf-8"))
                        items_map = ist.get("items") if isinstance(ist, dict) else None
                        if isinstance(items_map, dict):
                            stubs = [
                                {
                                    "media_id": str(mid),
                                    "title": str(meta.get("title") or mid),
                                    "rel_path": str(meta.get("rel_path") or ""),
                                }
                                for mid, meta in items_map.items()
                                if isinstance(meta, dict) and meta.get("is_stub")
                            ]
                            entry["ima_stub_count"] = len(stubs)
                            entry["ima_stub_items"] = stubs[:20]
                    except Exception:
                        pass
            if item.get("nas_connection_id"):
                entry["nas_connection_id"] = str(item.get("nas_connection_id"))
            if item.get("nas_remote_path"):
                entry["nas_remote_path"] = str(item.get("nas_remote_path"))
            if item.get("nas_protocol"):
                entry["nas_protocol"] = str(item.get("nas_protocol"))
            if item.get("nas_last_synced_at"):
                entry["nas_last_synced_at"] = str(item.get("nas_last_synced_at"))
            if item.get("svn_connection_id"):
                entry["svn_connection_id"] = str(item.get("svn_connection_id"))
            if item.get("svn_remote_path") is not None and item.get("source_type") == "svn":
                entry["svn_remote_path"] = str(item.get("svn_remote_path") or "")
            if item.get("svn_revision"):
                entry["svn_revision"] = str(item.get("svn_revision"))
            if item.get("svn_last_synced_at"):
                entry["svn_last_synced_at"] = str(item.get("svn_last_synced_at"))
            if item.get("feishu_connection_id"):
                entry["feishu_connection_id"] = str(item.get("feishu_connection_id"))
            if item.get("feishu_space_id"):
                entry["feishu_space_id"] = str(item.get("feishu_space_id"))
            if item.get("feishu_node_token"):
                entry["feishu_node_token"] = str(item.get("feishu_node_token"))
            if item.get("feishu_last_synced_at"):
                entry["feishu_last_synced_at"] = str(item.get("feishu_last_synced_at"))
            if item.get("source_type") == "feishu":
                fs_state_file = vpath / FEISHU_SYNC_STATE_FILENAME
                if fs_state_file.is_file():
                    try:
                        fst = json.loads(fs_state_file.read_text(encoding="utf-8"))
                        f_items = fst.get("items") if isinstance(fst, dict) else None
                        if isinstance(f_items, dict):
                            entry["feishu_stub_count"] = sum(
                                1 for m in f_items.values() if isinstance(m, dict) and m.get("is_stub")
                            )
                    except Exception:
                        pass
            if item.get("dingtalk_target_id"):
                entry["dingtalk_target_id"] = str(item.get("dingtalk_target_id"))
            if item.get("dingtalk_last_synced_at"):
                entry["dingtalk_last_synced_at"] = str(item.get("dingtalk_last_synced_at"))
            if item.get("dingtalk_last_partial_at"):
                entry["last_partial_at"] = str(item.get("dingtalk_last_partial_at"))
            if item.get("source_type") in DINGTALK_SYNC_SOURCE_TYPES:
                if item.get("dingtalk_dm_skipped_count") is not None:
                    entry["dm_skipped_count"] = int(item.get("dingtalk_dm_skipped_count") or 0)
                fm_val = str(item.get("dingtalk_fetch_mode") or "")
                if not fm_val and item.get("source_type") == "dingtalk_chat":
                    fm_val = _read_wal_fetch_mode_ro(vpath)
                if fm_val:
                    entry["fetch_mode"] = fm_val
                dt_state_file = vpath / DINGTALK_SYNC_STATE_FILENAME
                if dt_state_file.is_file():
                    try:
                        dst = json.loads(dt_state_file.read_text(encoding="utf-8"))
                        if isinstance(dst, dict):
                            stubs_dt = dst.get("stub_items") if isinstance(dst.get("stub_items"), list) else []
                            pend_dt = dst.get("pending_tasks") if isinstance(dst.get("pending_tasks"), list) else []
                            entry["dingtalk_stub_count"] = len(stubs_dt)
                            entry["dingtalk_stub_items"] = stubs_dt[:20]
                            entry["dingtalk_pending_count"] = len(pend_dt)
                            entry["dingtalk_pending_items"] = pend_dt[:20]
                    except Exception:
                        pass

            svc = self.gateway.services.get(vid)
            if svc is None and ((cfg.index_root / "current.json").is_file() or (cfg.index_root / "bm25.sqlite").is_file()):
                try:
                    svc = self.gateway.upsert_vault(vid, vpath)
                except Exception:
                    svc = None

            st: dict[str, Any] | None = None
            lst: dict[str, Any] | None = None
            if svc is not None:
                try:
                    st = svc.tool_status()
                    lst = svc.tool_list({"limit": 300})
                except IndexUnavailableError:
                    st = None
                    lst = None

            if svc is not None and st is not None and lst is not None:
                st = svc.tool_status()
                lst = svc.tool_list({"limit": 300})
                storage = self._get_vault_storage_bytes(vid, cfg, str(st.get("generation_id") or ""), st)
                entry.update({
                    "ready": True,
                    "generation_id": st.get("generation_id", ""),
                    "generated_at": to_shanghai_iso(str(st.get("generated_at", "") or "")),
                    "docs": st.get("docs", 0),
                    "source_bytes": storage["source_bytes"],
                    "workspace_bytes": storage["workspace_bytes"],
                    "pages": st.get("pages", 0),
                    "sections": st.get("sections", 0),
                    "wiki_docs": st.get("wiki_docs", 0),
                    "wiki_sections": st.get("wiki_sections", 0),
                    "orphan_docs": st.get("orphan_docs", 0),
                    "docs_with_visual": st.get("docs_with_visual", 0),
                    "active_memory_notes": st.get("active_memory_notes", 0),
                    "sample_sources": [d["source"] for d in (lst.get("docs") or lst.get("documents") or [])[:200]],
                })
            else:
                mem_cnt = len(MemoryStore(vpath, scrub_fn=scrub_secrets).list_notes(status="active"))
                storage = self._get_vault_storage_bytes(vid, cfg, "", None)
                entry.update({
                    "ready": False,
                    "generation_id": "",
                    "docs": 0,
                    "source_bytes": storage["source_bytes"],
                    "workspace_bytes": storage["workspace_bytes"],
                    "sections": 0,
                    "wiki_docs": 0,
                    "active_memory_notes": mem_cnt,
                    "sample_sources": [],
                })

            entry["updated_at"] = _resolve_vault_updated_at(
                entry.get("generated_at"),
                entry.get("ima_last_synced_at"),
                entry.get("dingtalk_last_synced_at"),
            )

            # Attach cached compilation backlog counts + active compile job status
            try:
                gen_id = str(entry.get("generation_id") or "")
                w_mtime = cfg.wiki_root.stat().st_mtime_ns if cfg.wiki_root.is_dir() else 0
                eff_skip_csv, eff_rollup = self._effective_compile_flags(cfg, rt_once)
                cache_sig = (gen_id, w_mtime, eff_skip_csv, eff_rollup)
                cached_plan = self._compile_plan_cache.get(vid)
                if cached_plan is not None and cached_plan[0] == cache_sig:
                    plan_counts = cached_plan[1]
                else:
                    pinfo = plan_compilation(vpath, skip_csv=eff_skip_csv, project_rollup=eff_rollup)
                    plan_counts = {
                        "uncompiled_count": len(pinfo.get("uncompiled_sources") or []),
                        "stale_count": len(pinfo.get("stale_pages") or []),
                        "cluster_count": int(pinfo.get("cluster_count") or 0),
                    }
                    self._compile_plan_cache[vid] = (cache_sig, plan_counts)
                entry.update(plan_counts)
            except Exception:
                entry.setdefault("uncompiled_count", 0)
                entry.setdefault("stale_count", 0)
                entry.setdefault("cluster_count", 0)

            with self._job_lock:
                c_jid = self._active_compile_jobs.get(vid)
                if c_jid and c_jid in self._jobs:
                    c_copy = dict(self._jobs[c_jid])
                    if isinstance(c_copy.get("progress"), dict):
                        c_copy["progress"] = dict(c_copy["progress"])
                    entry["compile_job"] = c_copy
                s_jid = self._active_sync_jobs.get(vid)
                if s_jid and s_jid in self._jobs:
                    s_copy = dict(self._jobs[s_jid])
                    if isinstance(s_copy.get("progress"), dict):
                        s_copy["progress"] = dict(s_copy["progress"])
                    entry["sync_job"] = s_copy

            if entry.get("source_available") is not False:
                try:
                    now_u = time.monotonic()
                    with self._lock:
                        cached_u = self._unsynced_cache.get(vid)
                    if cached_u is not None and (now_u - cached_u[0]) < 3.0:
                        uinfo = cached_u[1]
                    else:
                        uinfo = detect_unsynced_sources(vpath, config_dir=self.config_dir)
                        with self._lock:
                            self._unsynced_cache[vid] = (time.monotonic(), uinfo)
                    entry["unsynced_count"] = int(uinfo.get("unsynced_count") or 0)
                    entry["unsynced_sample"] = list(uinfo.get("sample_paths") or [])
                except Exception:
                    entry.setdefault("unsynced_count", 0)
                    entry.setdefault("unsynced_sample", [])
            else:
                entry["unsynced_count"] = 0
                entry["unsynced_sample"] = []

            try:
                cfg_enr = VaultConfig.load(vpath)
                entry["enrich_profile"] = cfg_enr.enrich_profile
                mf_p = cfg_enr.mirrors_root / ".manifest.json"
                if mf_p.is_file():
                    mf_obj = json.loads(mf_p.read_text(encoding="utf-8"))
                    if isinstance(mf_obj, dict):
                        entry["enrich_pending_count"] = sum(
                            1
                            for mval in mf_obj.values()
                            if isinstance(mval, dict)
                            and str(mval.get("enrich_state") or "").strip().lower() == "pending"
                        )
                    else:
                        entry["enrich_pending_count"] = 0
                else:
                    entry["enrich_pending_count"] = 0
            except Exception:
                entry.setdefault("enrich_pending_count", 0)

            out.append(entry)
        return out

    def get_vault_record(self, vault_id: str) -> dict[str, Any]:
        with self._lock:
            for item in self._load_console_data().get("vaults") or []:
                if isinstance(item, dict) and str(item.get("id")) == vault_id:
                    return dict(item)
        raise KeyError(f"Unknown vault_id '{vault_id}'")

    def get_vault_path(self, vault_id: str) -> Path:
        rec = self.get_vault_record(vault_id)
        if rec.get("kind") == "remote":
            raise ValueError(f"知识库 '{vault_id}' 为远程网关知识库，原件与记忆存储在提供端电脑上")
        raw_p = str(rec.get("path") or "").strip()
        if not raw_p:
            raise KeyError(f"Missing local path for vault_id '{vault_id}'")
        return Path(raw_p).expanduser().resolve()

    def _find_existing_local_vault(self, vaults: list[dict[str, Any]], target: Path) -> dict[str, Any] | None:
        """Deduplicate onboarding against both workspace paths and external primary source roots."""
        for v in vaults:
            if not isinstance(v, dict) or v.get("kind") == "remote":
                continue
            raw_p = str(v.get("path") or "").strip()
            if raw_p:
                try:
                    vp = Path(raw_p).expanduser().resolve()
                    if vp == target:
                        return v
                except OSError:
                    vp = None
            else:
                vp = None
            raw_sp = str(v.get("sources_path") or "").strip()
            if raw_sp:
                try:
                    if Path(raw_sp).expanduser().resolve() == target:
                        return v
                except OSError:
                    pass
            if vp is not None and vp.is_dir():
                try:
                    cfg_v = VaultConfig.load(vp)
                    if cfg_v.sources_root.resolve() == target:
                        return v
                except Exception:
                    pass
        return None

    def _allocate_managed_workspace(self, vid: str) -> Path:
        base_root = self.vaults_dir
        base_root.mkdir(parents=True, exist_ok=True)
        cand = base_root / vid
        if not cand.exists():
            return cand
        idx = 2
        while (base_root / f"{vid}-{idx}").exists():
            idx += 1
        return base_root / f"{vid}-{idx}"

    def onboard_and_register(
        self,
        *,
        path: str,
        vault_id: str = "",
        name: str = "",
        layout: str = "",
        adopt_loose_files: bool = True,
        auto_compile: bool | None = None,
        storage_mode: str = "auto",
    ) -> dict[str, Any]:
        smode = (storage_mode or "auto").strip().lower()
        if smode not in {"auto", "managed", "in_place"}:
            raise ValueError(f"Unsupported storage_mode '{storage_mode}'; choose 'auto', 'managed', or 'in_place'")

        target = Path(path).expanduser().resolve()
        info = inspect_folder(target)

        # Deduplicate against BOTH registered workspace paths and external source paths
        with self._lock:
            data = self._load_console_data()
            vaults = list(data.get("vaults") or [])
            existing_rec = self._find_existing_local_vault(vaults, target)
            existing_ids = {str(v.get("id")) for v in vaults if isinstance(v, dict)}

        if existing_rec is not None:
            vid = str(existing_rec["id"])
            registered_path = Path(str(existing_rec["path"])).expanduser().resolve()
            sync_rep = sync_vault(
                registered_path,
                vault_id=vid,
                config_dir=self.config_dir,
                rebuild=True,
                enrich_mode="async",
            )
            self._enrichment_scheduler.notify_vault(vid)
            cfg_ex = VaultConfig.load(registered_path)
            rep: dict[str, Any] = {
                "path": str(registered_path),
                "workspace_path": str(registered_path),
                "sources_path": str(cfg_ex.sources_root),
                "storage_mode": cfg_ex.storage_mode,
                "name": cfg_ex.name,
                "layout": cfg_ex.layout,
                "onboard_mode": "already_registered",
                "moved_entries": [],
                "sync": sync_rep,
            }
        else:
            clean_req_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", vault_id.strip()).strip("-")
            if clean_req_id and clean_req_id in existing_ids:
                raise ValueError(f"知识库 ID '{clean_req_id}' 已存在，请更换一个标识")

            eff_mode = ("in_place" if info["kind"] == "existing_vault" else "managed") if smode == "auto" else smode
            if eff_mode == "managed":
                if info["kind"] == "existing_vault":
                    raise ValueError("该目录本身已是完整的知识库工作区，请使用原地接入模式，无需重复套壳")
                sug_name = (name or info.get("suggested_name") or target.name or "knowledge-vault").strip()
                vid = clean_req_id if clean_req_id else _slugify_vault_id(sug_name, existing_ids)
                ws_dir = self._allocate_managed_workspace(vid)
                rep = create_managed_vault(
                    ws_dir,
                    source_dir=target,
                    name=name or None,
                    layout=layout or None,
                    run_sync=True,
                    config_dir=self.config_dir,
                    vault_id=vid,
                    enrich_mode="async",
                )
                registered_path = ws_dir
                new_record: dict[str, Any] = {
                    "id": vid,
                    "path": str(ws_dir),
                    "storage_mode": "managed",
                    "sources_path": str(target),
                    "added_at": _now_iso(),
                }
            else:
                vid_guess = clean_req_id if clean_req_id else _slugify_vault_id((name or info.get("suggested_name") or target.name or "knowledge-vault").strip(), existing_ids)
                rep = onboard_folder(
                    target,
                    name=name or None,
                    layout=layout or None,
                    adopt_loose_files=adopt_loose_files,
                    run_sync=True,
                    config_dir=self.config_dir,
                    vault_id=vid_guess,
                    enrich_mode="async",
                )
                vid = clean_req_id if clean_req_id else _slugify_vault_id(rep["name"], existing_ids)
                registered_path = target
                new_record = {
                    "id": vid,
                    "path": str(target),
                    "storage_mode": "in_place",
                    "added_at": _now_iso(),
                }

            rt_asst = self._resolve_assistant_llm_runtime()
            cur_base = str(rt_asst.get("base_url") or "").strip().rstrip("/")
            cur_model = str(rt_asst.get("model") or "").strip()
            try:
                cfg_onb = VaultConfig.load(registered_path)
                assert_vault_llm_allowed(cfg_onb, cur_base, vault_id=vid, config_dir=self.config_dir)
                should_auto_enable = True
            except PermissionError:
                should_auto_enable = False
            except Exception:
                should_auto_enable = False

            def _append_onboard(tx: _StateTx) -> None:
                vaults = list(tx.console.get("vaults") or [])
                if any(isinstance(v, dict) and str(v.get("id")) == vid for v in vaults):
                    raise ValueError(f"知识库 ID '{vid}' 已存在，请更换一个标识")
                vaults.append(new_record)
                tx.console["vaults"] = vaults
                if should_auto_enable:
                    _enable_vault_in_tx(tx, vid, base_url=cur_base, model=cur_model)

            self._mutate_state(_append_onboard)

        self.gateway.upsert_vault(vid, registered_path)
        self._compile_plan_cache.pop(vid, None)
        self._refresh_watcher_targets()
        self._enrichment_scheduler.notify_vault(vid)
        rt = self._resolve_llm_runtime()
        should_compile = rt["auto_compile_on_sync"] if auto_compile is None else bool(auto_compile)
        compile_job: dict[str, Any] | None = None
        uncompiled_cnt = 0
        try:
            eff_skip_csv, eff_rollup = self._effective_compile_flags(VaultConfig.load(registered_path), rt)
            plan_info = plan_compilation(registered_path, skip_csv=eff_skip_csv, project_rollup=eff_rollup)
            uncompiled_cnt = len(plan_info.get("uncompiled_sources") or [])
        except Exception:
            uncompiled_cnt = 0
        if should_compile and rt["ready"] and uncompiled_cnt > 0:
            compile_job = self.start_compile_job(vid, trigger="onboard")
        elif rt["ready"]:
            self.maybe_auto_generate_domain_profile_async(vid, reason="onboard")
        return {
            "vault_id": vid,
            **rep,
            "uncompiled_count": uncompiled_cnt,
            "llm_ready": rt["ready"],
            "compile_job": compile_job,
        }

    def import_folder(self, *, vault_id: str, external_folder: str, target_subfolder: str = "") -> dict[str, Any]:
        vpath = self.get_vault_path(vault_id)
        rep = import_external_folder(
            vpath,
            external_folder,
            target_subfolder=target_subfolder or None,
            run_sync=True,
            config_dir=self.config_dir,
            vault_id=vault_id,
            enrich_mode="async",
        )
        self.gateway.upsert_vault(vault_id, vpath)
        self._compile_plan_cache.pop(vault_id, None)
        self._refresh_watcher_targets()
        self._enrichment_scheduler.notify_vault(vault_id)
        rt = self._resolve_llm_runtime()
        compile_job: dict[str, Any] | None = None
        if rt["ready"] and rt["auto_compile_on_sync"]:
            compile_job = self.start_compile_job(vault_id, trigger="import")
        if rt["ready"] and (not compile_job or compile_job.get("status") != "running"):
            self.maybe_auto_generate_domain_profile_async(vault_id, reason="import")
        return {"vault_id": vault_id, **rep, "llm_ready": rt["ready"], "compile_job": compile_job}

    def mount_folder(self, *, vault_id: str, external_folder: str, mount_name: str = "") -> dict[str, Any]:
        vpath = self.get_vault_path(vault_id)
        rep = mount_source_folder(
            vpath,
            external_folder,
            mount_name=mount_name or None,
            run_sync=True,
            config_dir=self.config_dir,
            vault_id=vault_id,
            enrich_mode="async",
        )
        self.gateway.upsert_vault(vault_id, vpath)
        self._compile_plan_cache.pop(vault_id, None)
        self._refresh_watcher_targets()
        self._enrichment_scheduler.notify_vault(vault_id)
        rt = self._resolve_llm_runtime()
        compile_job: dict[str, Any] | None = None
        if rt["ready"] and rt["auto_compile_on_sync"]:
            compile_job = self.start_compile_job(vault_id, trigger="mount")
        if rt["ready"] and (not compile_job or compile_job.get("status") != "running"):
            self.maybe_auto_generate_domain_profile_async(vault_id, reason="mount")
        return {"vault_id": vault_id, **rep, "llm_ready": rt["ready"], "compile_job": compile_job}

    def unmount_folder(self, *, vault_id: str, mount_name: str, purge_mirrors: bool = True) -> dict[str, Any]:
        vpath = self.get_vault_path(vault_id)
        rep = unmount_source_folder(
            vpath,
            mount_name,
            purge_mirrors=purge_mirrors,
            rebuild=True,
        )
        self.gateway.upsert_vault(vault_id, vpath)
        self._compile_plan_cache.pop(vault_id, None)
        self._refresh_watcher_targets()
        return {"vault_id": vault_id, **rep}

    def relink_vault_source(
        self,
        *,
        vault_id: str,
        new_source_dir: str,
        mount_name: str = "",
    ) -> dict[str, Any]:
        vpath = self.get_vault_path(vault_id)
        rep = relink_source_path(
            vpath,
            new_source_dir,
            mount_name=mount_name or None,
            run_sync=True,
            config_dir=self.config_dir,
            vault_id=vault_id,
            enrich_mode="async",
        )
        if not (mount_name or "").strip():
            def _update_relink(tx: _StateTx) -> None:
                changed = False
                for v in tx.console.get("vaults") or []:
                    if isinstance(v, dict) and str(v.get("id")) == vault_id and v.get("kind") != "remote":
                        v["sources_path"] = rep["new_path"]
                        v["storage_mode"] = "managed"
                        changed = True
                tx.save_console = changed

            self._mutate_state(_update_relink)
        self.gateway.upsert_vault(vault_id, vpath)
        self._compile_plan_cache.pop(vault_id, None)
        self._refresh_watcher_targets()
        self._enrichment_scheduler.notify_vault(vault_id)
        return {"vault_id": vault_id, **rep}

    def sync_registered_vault(
        self,
        vault_id: str,
        *,
        force: bool = False,
        trigger: str | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        eff_trigger = trigger if trigger is not None else getattr(self._sync_trigger_tls, "trigger", "manual")
        eff_on_progress = on_progress if on_progress is not None else getattr(self._sync_trigger_tls, "on_progress", None)
        rec = self.get_vault_record(vault_id)
        vpath = self.get_vault_path(vault_id)
        ima_report: dict[str, Any] | None = None
        dingtalk_report: dict[str, Any] | None = None
        nas_report: dict[str, Any] | None = None
        svn_report: dict[str, Any] | None = None
        feishu_report: dict[str, Any] | None = None
        src_type = str(rec.get("source_type") or "")
        if src_type == "ima" and rec.get("ima_kb_id") and eff_trigger != "watcher":
            creds = self._load_ima_credentials()
            cid = str(creds.get("client_id") or "").strip()
            akey = str(creds.get("api_key") or "").strip()
            if not cid or not akey:
                raise ValueError("尚未配置腾讯 ima API 凭证，请先重新授权或填写 Client ID 与 API Key")
            client = ImaClient(cid, akey)
            ima_report = sync_ima_kb_to_vault(
                client,
                kb_id=str(rec["ima_kb_id"]),
                kb_name=str(rec.get("name") or vault_id),
                vault_dir=vpath,
                force=force,
                config_dir=self.config_dir,
                progress_cb=eff_on_progress,
            )
            self._update_ima_vault_sync_ts(vault_id, str(ima_report.get("synced_at") or ""))
            rep = dict(ima_report.get("vault_sync") or {})
        elif src_type == "nas" and rec.get("nas_connection_id") and eff_trigger != "watcher":
            conn = self._get_nas_connection(str(rec["nas_connection_id"]))
            _, nas_client = create_nas_client(
                str(conn.get("protocol") or "auto"),
                str(conn.get("base_url") or ""),
                str(conn.get("username") or ""),
                str(conn.get("password") or ""),
                insecure_tls=bool(conn.get("insecure_tls", False)),
            )
            try:
                nas_report = sync_nas_to_vault(
                    nas_client,
                    connection_id=str(conn["id"]),
                    remote_path=str(rec.get("nas_remote_path") or "/"),
                    vault_name=str(rec.get("name") or vault_id),
                    vault_dir=vpath,
                    force=force,
                    config_dir=self.config_dir,
                    progress_cb=eff_on_progress,
                )
            finally:
                nas_client.close()
            self._update_nas_vault_sync_ts(vault_id, str(nas_report.get("synced_at") or ""))
            rep = dict(nas_report.get("vault_sync") or {})
        elif src_type == "svn" and rec.get("svn_connection_id") and eff_trigger != "watcher":
            conn = self._get_svn_connection(str(rec["svn_connection_id"]))
            svn_client = SvnDavClient(
                str(conn.get("repo_url") or ""),
                str(conn.get("username") or ""),
                str(conn.get("password") or ""),
                insecure_tls=bool(conn.get("insecure_tls", False)),
            )
            svn_report = sync_svn_to_vault(
                svn_client,
                connection_id=str(conn["id"]),
                remote_path=str(rec.get("svn_remote_path") or ""),
                vault_name=str(rec.get("name") or vault_id),
                vault_dir=vpath,
                force=force,
                config_dir=self.config_dir,
                progress_cb=eff_on_progress,
            )
            self._update_svn_vault_sync_meta(
                vault_id,
                str(svn_report.get("synced_at") or ""),
                str(svn_report.get("revision") or ""),
            )
            rep = dict(svn_report.get("vault_sync") or {})
        elif src_type == "feishu" and rec.get("feishu_connection_id") and eff_trigger != "watcher":
            fs_client = self._make_feishu_client(str(rec["feishu_connection_id"]))
            feishu_report = sync_feishu_to_vault(
                fs_client,
                connection_id=str(rec["feishu_connection_id"]),
                space_id=str(rec.get("feishu_space_id") or ""),
                root_node_token=str(rec.get("feishu_node_token") or ""),
                vault_name=str(rec.get("name") or vault_id),
                vault_dir=vpath,
                force=force,
                config_dir=self.config_dir,
                progress_cb=eff_on_progress,
            )
            self._update_feishu_vault_sync_ts(vault_id, str(feishu_report.get("synced_at") or ""))
            rep = dict(feishu_report.get("vault_sync") or {})
        elif src_type in DINGTALK_SYNC_SOURCE_TYPES and eff_trigger != "watcher":
            vcfg = VaultConfig.load(vpath)
            if vcfg.redaction_state in _PRIVACY_ACTIVE_REDACTION_STATES:
                code = "REDACTION_IN_PROGRESS" if vcfg.redaction_state == "pending" else "REDACTION_FAILED"
                raise ConflictError(f"知识库 '{vault_id}' 正在执行脱敏隔离或上次脱敏失败 ({vcfg.redaction_state})，禁止同步", code=code)
            dt_cfg = self._get_dingtalk_config()
            prof = str(rec.get("dingtalk_profile") or dt_cfg.get("active_profile") or "").strip()
            if not prof:
                raise ValueError("尚未登录或选定钉钉组织账号，请先扫码连接钉钉")
            dt_priv = is_private_vault(vcfg, vault_id=vault_id, config_dir=self.config_dir)
            exp_epoch = int(vcfg.redaction_epoch)
            dt_filter = rec.get("dingtalk_filter") if isinstance(rec.get("dingtalk_filter"), dict) else {}
            if src_type == "dingtalk_wiki":
                if not rec.get("dingtalk_target_id"):
                    rep = sync_vault(
                        vpath,
                        vault_id=vault_id,
                        force=force,
                        config_dir=self.config_dir,
                        rebuild=True,
                        enrich_mode="async",
                        on_progress=eff_on_progress,
                    )
                    self._enrichment_scheduler.notify_vault(vault_id)
                else:
                    dingtalk_report = sync_dingtalk_wiki_to_vault(
                        self.dws_runner,
                        profile=prof,
                        workspace_id=str(rec["dingtalk_target_id"]),
                        workspace_name=str(rec.get("name") or vault_id),
                        vault_dir=vpath,
                        config_dir=self.config_dir,
                        force=force,
                        sensitive=dt_priv,
                        expected_redaction_epoch=exp_epoch,
                        on_progress=eff_on_progress,
                    )
                    rep = dict(dingtalk_report.get("index_report") or {})
            elif src_type == "dingtalk_minutes":
                dingtalk_report = sync_dingtalk_minutes_to_vault(
                    self.dws_runner,
                    profile=prof,
                    scope=str(dt_filter.get("scope") or "all"),
                    days=int(dt_filter.get("days") if dt_filter.get("days") is not None else 90),
                    tag_id=str(dt_filter.get("tag_id") or ""),
                    vault_name=str(rec.get("name") or vault_id),
                    vault_dir=vpath,
                    config_dir=self.config_dir,
                    force=force,
                    sensitive=dt_priv,
                    expected_redaction_epoch=exp_epoch,
                    on_progress=eff_on_progress,
                )
                rep = dict(dingtalk_report.get("index_report") or {})
            else:
                scope_mode = str(dt_filter.get("chat_scope_mode") or "allowlist")
                conv_ids = list(dt_filter.get("conversation_ids") or ())
                if not conv_ids and scope_mode == "allowlist":
                    raw_tid = str(rec.get("dingtalk_target_id") or "")
                    if raw_tid.startswith("allowlist:"):
                        conv_ids = [x.strip() for x in raw_tid[len("allowlist:"):].split(",") if x.strip()]
                chat_days = _normalize_chat_lookback_days(dt_filter.get("days"), default=7)
                dingtalk_report = sync_dingtalk_chat_to_vault(
                    self.dws_runner,
                    profile=prof,
                    vault_dir=vpath,
                    chat_scope_mode=scope_mode,
                    conversation_ids=conv_ids,
                    vault_name=str(rec.get("name") or vault_id),
                    config_dir=self.config_dir,
                    force=force,
                    sensitive=dt_priv,
                    expected_redaction_epoch=exp_epoch,
                    on_progress=eff_on_progress,
                    edit_lookback_days=chat_days,
                )
                rep = dict(dingtalk_report.get("index_report") or {})
            if dingtalk_report is not None:
                dt_st = str(dingtalk_report.get("status") or "").upper()
                if not dingtalk_report.get("aborted"):
                    self._update_dingtalk_vault_sync_meta(
                        vault_id,
                        synced_at=str(dingtalk_report.get("synced_at") or ""),
                        dt_status=dt_st,
                        dm_skipped_count=dingtalk_report.get("dm_skipped_count"),
                        fetch_mode=str(dingtalk_report.get("fetch_mode") or ""),
                    )
        else:
            rep = sync_vault(
                vpath,
                vault_id=vault_id,
                force=force,
                config_dir=self.config_dir,
                rebuild=True,
                enrich_mode="async",
                on_progress=eff_on_progress,
            )
            self._enrichment_scheduler.notify_vault(vault_id)
        self.gateway.upsert_vault(vault_id, vpath)
        with self._lock:
            self._compile_plan_cache.pop(vault_id, None)
            self._unsynced_cache.pop(vault_id, None)
        out = {"vault_id": vault_id, **rep}
        if ima_report is not None:
            out["ima_sync"] = ima_report
        if nas_report is not None:
            out["nas_sync"] = nas_report
        if svn_report is not None:
            out["svn_sync"] = svn_report
        if feishu_report is not None:
            out["feishu_sync"] = feishu_report
        if dingtalk_report is not None:
            out["dingtalk_sync"] = dingtalk_report
        return out

    # ---- Tencent ima Read-Only Integration (v0.6.0 M2) ----

    def _ima_creds_file(self) -> Path:
        return self.config_dir / "ima_credentials.json"

    def _load_ima_credentials(self) -> dict[str, Any]:
        p = self._ima_creds_file()
        if not p.is_file():
            return {}
        try:
            parsed = json.loads(p.read_text(encoding="utf-8"))
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    def _save_ima_credentials_file(self, payload: dict[str, Any]) -> None:
        p = self._ima_creds_file()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, p)
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass

    def _update_ima_vault_sync_ts(self, vault_id: str, synced_at: str) -> None:
        if not synced_at:
            return
        def _mut(tx: _StateTx) -> None:
            for v in tx.console.get("vaults") or []:
                if isinstance(v, dict) and str(v.get("id") or "") == vault_id:
                    v["ima_last_synced_at"] = synced_at
                    break
        self._mutate_state(_mut)

    def get_ima_status(self) -> dict[str, Any]:
        creds = self._load_ima_credentials()
        cid = str(creds.get("client_id") or "").strip()
        akey = str(creds.get("api_key") or "").strip()
        has_creds = bool(cid and akey)
        with self._lock:
            data = self._load_console_data()
        connected_vaults: list[dict[str, Any]] = []
        for v in data.get("vaults") or []:
            if isinstance(v, dict) and v.get("source_type") == "ima":
                connected_vaults.append({
                    "vault_id": str(v.get("id") or ""),
                    "name": str(v.get("name") or v.get("id") or ""),
                    "ima_kb_id": str(v.get("ima_kb_id") or ""),
                    "last_synced_at": str(v.get("ima_last_synced_at") or ""),
                })
        return {
            "connected": has_creds,
            "has_credentials": has_creds,
            "client_id_masked": _mask_secret(cid),
            "api_key_masked": _mask_secret(akey),
            "updated_at": str(creds.get("updated_at") or ""),
            "vaults": connected_vaults,
        }

    def _enrich_ima_kbs(self, kbs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        with self._lock:
            data = self._load_console_data()
        by_kb_id: dict[str, dict[str, Any]] = {}
        for v in data.get("vaults") or []:
            if isinstance(v, dict) and v.get("source_type") == "ima" and v.get("ima_kb_id"):
                by_kb_id[str(v["ima_kb_id"])] = v
        enriched: list[dict[str, Any]] = []
        for kb in kbs:
            kid = str(kb.get("kb_id") or "")
            linked = by_kb_id.get(kid)
            enriched.append({
                **kb,
                "connected_vault_id": str(linked.get("id") or "") if linked else "",
                "last_synced_at": str(linked.get("ima_last_synced_at") or "") if linked else "",
            })
        return enriched

    def save_ima_credentials(
        self,
        client_id: str,
        api_key: str,
        *,
        verify: bool = True,
        client_factory: Callable[[str, str], Any] | None = None,
    ) -> dict[str, Any]:
        cid = str(client_id or "").strip()
        akey = str(api_key or "").strip()
        if not cid or not akey:
            raise ValueError("请填写完整的 ima Client ID 与 API Key")
        kbs: list[dict[str, Any]] = []
        if verify:
            cli = client_factory(cid, akey) if client_factory is not None else ImaClient(cid, akey)
            try:
                probe = cli.test_connection()
                kbs = list(probe.get("kbs") or [])
            except ImaOpenApiError as exc:
                raise ValueError(str(exc)) from exc
        updated_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self._save_ima_credentials_file({
            "client_id": cid,
            "api_key": akey,
            "updated_at": updated_at,
        })
        status = self.get_ima_status()
        status["kbs"] = self._enrich_ima_kbs(kbs)
        return status

    def clear_ima_credentials(self) -> dict[str, Any]:
        p = self._ima_creds_file()
        if p.is_file():
            try:
                p.unlink()
            except OSError:
                pass
        return self.get_ima_status()

    def list_ima_kbs(
        self,
        *,
        client_factory: Callable[[str, str], Any] | None = None,
    ) -> dict[str, Any]:
        creds = self._load_ima_credentials()
        cid = str(creds.get("client_id") or "").strip()
        akey = str(creds.get("api_key") or "").strip()
        if not cid or not akey:
            raise ValueError("尚未连接腾讯 ima，请先登录获取或输入 Client ID 与 API Key")
        cli = client_factory(cid, akey) if client_factory is not None else ImaClient(cid, akey)
        try:
            kbs = cli.list_knowledge_bases()
        except ImaOpenApiError as exc:
            raise ValueError(str(exc)) from exc
        return {"kbs": self._enrich_ima_kbs(kbs)}

    def connect_ima_kb(
        self,
        *,
        kb_id: str,
        kb_name: str = "",
        vault_id: str = "",
        sync_now: bool = True,
        async_sync: bool = True,
        client_factory: Callable[[str, str], Any] | None = None,
    ) -> dict[str, Any]:
        kid = str(kb_id or "").strip()
        if not kid:
            raise ValueError("缺少 ima 知识库 ID")
        creds = self._load_ima_credentials()
        cid = str(creds.get("client_id") or "").strip()
        akey = str(creds.get("api_key") or "").strip()
        if not cid or not akey:
            raise ValueError("尚未连接腾讯 ima，请先保存 Client ID 与 API Key")
        display_name = str(kb_name or "").strip() or f"ima-{kid[:8]}"
        rt_asst = self._resolve_assistant_llm_runtime()
        cur_base = str(rt_asst.get("base_url") or "").strip().rstrip("/")
        cur_model = str(rt_asst.get("model") or "").strip()

        def _mut_register(tx: _StateTx) -> tuple[str, Path, bool]:
            vaults = list(tx.console.get("vaults") or [])
            for existing in vaults:
                if isinstance(existing, dict) and existing.get("source_type") == "ima" and str(existing.get("ima_kb_id") or "") == kid:
                    vid_ex = str(existing["id"])
                    return vid_ex, Path(str(existing["path"])).expanduser().resolve(), False
            existing_ids = {str(v.get("id") or "") for v in vaults if isinstance(v, dict)}
            reused_vid = ""
            reused_dir: Path | None = None
            disk_taken: set[str] = set()
            if self.vaults_dir.is_dir():
                for cand in sorted(self.vaults_dir.iterdir(), key=lambda p: p.name):
                    if not cand.is_dir():
                        continue
                    try:
                        if not any(cand.iterdir()):
                            continue
                    except OSError:
                        continue
                    disk_taken.add(cand.name)
                    if cand.name in existing_ids:
                        continue
                    st_file = cand / ".ima_sync_state.json"
                    if not (cand / "vault.json").is_file() or not st_file.is_file():
                        continue
                    try:
                        st_raw = json.loads(st_file.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    if isinstance(st_raw, dict) and str(st_raw.get("kb_id") or "") == kid:
                        reused_vid = cand.name
                        reused_dir = cand.resolve()
                        break
            req_vid = str(vault_id or "").strip()
            taken_ids = existing_ids | disk_taken
            if reused_vid and reused_dir is not None and (not req_vid or req_vid == reused_vid):
                new_vid = reused_vid
                vdir = reused_dir
                vcfg_path = vdir / "vault.json"
                try:
                    vc_raw = json.loads(vcfg_path.read_text(encoding="utf-8"))
                    if isinstance(vc_raw, dict):
                        vc_raw["name"] = display_name
                        _atomic_write_json(vcfg_path, vc_raw)
                except (OSError, ValueError):
                    pass
            elif req_vid and req_vid not in taken_ids:
                new_vid = req_vid
                vdir = (self.vaults_dir / new_vid).resolve()
                vdir.mkdir(parents=True, exist_ok=True)
                init_vault(vdir, layout="zh", name=display_name)
            else:
                new_vid = _slugify_vault_id(f"ima-{display_name}", taken_ids)
                vdir = (self.vaults_dir / new_vid).resolve()
                vdir.mkdir(parents=True, exist_ok=True)
                init_vault(vdir, layout="zh", name=display_name)
            vaults.append({
                "id": new_vid,
                "kind": "local",
                "source_type": "ima",
                "ima_kb_id": kid,
                "storage_mode": "managed",
                "name": display_name,
                "layout": "zh",
                "path": str(vdir),
                "ima_last_synced_at": "",
                "added_at": _resolve_vault_created_at({}, vdir) or _now_iso(),
            })
            tx.console["vaults"] = vaults
            _enable_vault_in_tx(tx, new_vid, base_url=cur_base, model=cur_model)
            return new_vid, vdir, True

        vid, vpath, created = self._mutate_state(_mut_register)
        cfg_check = VaultConfig.load(vpath)
        if (cfg_check.index_root / "current.json").is_file() or (cfg_check.index_root / "bm25.sqlite").is_file():
            self.gateway.upsert_vault(vid, vpath)

        job_rec: dict[str, Any] | None = None
        sync_res: dict[str, Any] | None = None
        if sync_now:
            if async_sync and client_factory is None:
                job_rec = self.start_sync_job(vid, force=False, trigger="manual")
            else:
                cli = client_factory(cid, akey) if client_factory is not None else ImaClient(cid, akey)
                sync_res = sync_ima_kb_to_vault(
                    cli,
                    kb_id=kid,
                    kb_name=display_name,
                    vault_dir=vpath,
                    config_dir=self.config_dir,
                )
                self._update_ima_vault_sync_ts(vid, str(sync_res.get("synced_at") or ""))
                self.gateway.upsert_vault(vid, vpath)
                with self._lock:
                    self._compile_plan_cache.pop(vid, None)
                    self._unsynced_cache.pop(vid, None)

        return {
            "ok": True,
            "created": created,
            "vault_id": vid,
            "name": display_name,
            "ima_kb_id": kid,
            "path": str(vpath),
            "job": job_rec,
            "sync_result": sync_res,
        }

    def disconnect_ima_kb(self, *, vault_id: str = "", clear_credentials: bool = False) -> dict[str, Any]:
        vid = str(vault_id or "").strip()
        removed_vault = False
        if vid:
            self.remove_vault_detailed(vid, cleanup_workspace=False)
            removed_vault = True
        if clear_credentials:
            self.clear_ima_credentials()
        return {
            "ok": True,
            "removed_vault": removed_vault,
            "vault_id": vid,
            "status": self.get_ima_status(),
        }

    # ---- NAS (Synology DSM / WebDAV) Read-Only Multi-Connection Integration ----

    def _nas_connections_file(self) -> Path:
        return self.config_dir / "nas_connections.json"

    def _load_nas_connections(self) -> list[dict[str, Any]]:
        p = self._nas_connections_file()
        if not p.is_file():
            return []
        try:
            parsed = json.loads(p.read_text(encoding="utf-8"))
            raw = parsed.get("connections") if isinstance(parsed, dict) else []
            return [c for c in (raw or []) if isinstance(c, dict) and c.get("id")]
        except (OSError, ValueError):
            return []

    def _save_nas_connections(self, conns: list[dict[str, Any]]) -> None:
        self._nas_connections_file().parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(self._nas_connections_file(), {"version": 1, "connections": conns}, private_mode=True)

    def _get_nas_connection(self, connection_id: str) -> dict[str, Any]:
        cid = str(connection_id or "").strip()
        if not cid:
            raise ValueError("缺少 NAS 连接 ID")
        with self._lock:
            conns = self._load_nas_connections()
        for c in conns:
            if str(c.get("id") or "") == cid:
                return dict(c)
        raise NasSyncError("未找到对应的 NAS 服务器配置，请重新添加", category="not_found")

    def _update_nas_vault_sync_ts(self, vault_id: str, synced_at: str) -> None:
        if not synced_at:
            return
        def _mut(tx: _StateTx) -> None:
            for v in tx.console.get("vaults") or []:
                if isinstance(v, dict) and str(v.get("id") or "") == vault_id:
                    v["nas_last_synced_at"] = synced_at
                    break
        self._mutate_state(_mut)

    def get_nas_status(self) -> dict[str, Any]:
        with self._lock:
            conns = self._load_nas_connections()
            data = self._load_console_data()
        vaults = [v for v in (data.get("vaults") or []) if isinstance(v, dict)]
        bound_counts: dict[str, int] = {}
        connected_vaults: list[dict[str, Any]] = []
        for v in vaults:
            if v.get("source_type") != "nas":
                continue
            cid = str(v.get("nas_connection_id") or "")
            if cid:
                bound_counts[cid] = bound_counts.get(cid, 0) + 1
            connected_vaults.append({
                "vault_id": str(v.get("id") or ""),
                "name": str(v.get("name") or v.get("id") or ""),
                "connection_id": cid,
                "protocol": str(v.get("nas_protocol") or ""),
                "remote_path": str(v.get("nas_remote_path") or "/"),
                "last_synced_at": str(v.get("nas_last_synced_at") or ""),
            })
        public_conns = [
            {
                "id": str(c.get("id") or ""),
                "name": str(c.get("name") or c.get("base_url") or ""),
                "protocol": str(c.get("protocol") or "auto"),
                "base_url": str(c.get("base_url") or ""),
                "username": str(c.get("username") or ""),
                "has_password": bool(c.get("password")),
                "password_masked": "••••" if c.get("password") else "",
                "insecure_tls": bool(c.get("insecure_tls", False)),
                "vault_count": bound_counts.get(str(c.get("id") or ""), 0),
                "updated_at": str(c.get("updated_at") or ""),
            }
            for c in conns
        ]
        return {"connections": public_conns, "connected_vaults": connected_vaults}

    def save_nas_connection(
        self,
        *,
        name: str = "",
        base_url: str,
        protocol: str = "auto",
        username: str = "",
        password: str = "",
        insecure_tls: bool = False,
        connection_id: str = "",
        verify: bool = True,
        client_factory: Callable[..., tuple[str, Any]] | None = None,
    ) -> dict[str, Any]:
        cid = str(connection_id or "").strip()
        raw_url = str(base_url or "").strip()
        if not raw_url:
            raise ValueError("请填写 NAS 服务器地址")
        req_proto = str(protocol or "auto").strip().lower()
        if req_proto not in ("auto", "synology", "webdav"):
            raise ValueError("不支持的 NAS 协议类型")
        uname = str(username or "").strip()
        pwd = str(password or "")
        with self._lock:
            conns = self._load_nas_connections()
            existing = next((c for c in conns if str(c.get("id") or "") == cid), None) if cid else None
            if existing is not None and not pwd:
                pwd = str(existing.get("password") or "")

        factory = client_factory or create_nas_client
        if verify:
            detected_proto, client = factory(
                req_proto,
                raw_url,
                uname,
                pwd,
                insecure_tls=bool(insecure_tls),
            )
            try:
                client.test_connection()
                resolved_url = str(getattr(client, "base_url", raw_url) or raw_url)
            finally:
                client.close()
        else:
            detected_proto = req_proto if req_proto != "auto" else "synology"
            resolved_url = normalize_nas_url(raw_url, default_port=5000 if detected_proto == "synology" else 0)

        display_name = str(name or "").strip() or (urlparse(resolved_url).hostname or resolved_url)
        now = _now_iso()
        saved_id = cid or f"nas-{secrets.token_hex(6)}"
        record = {
            "id": saved_id,
            "name": display_name,
            "protocol": detected_proto,
            "base_url": resolved_url,
            "username": uname,
            "password": pwd,
            "insecure_tls": bool(insecure_tls),
            "updated_at": now,
        }
        with self._lock:
            conns = self._load_nas_connections()
            idx = next((i for i, c in enumerate(conns) if str(c.get("id") or "") == saved_id), -1)
            if idx >= 0:
                conns[idx] = record
            else:
                conns.append(record)
            self._save_nas_connections(conns)
        return {"ok": True, "connection_id": saved_id, "protocol": detected_proto, "status": self.get_nas_status()}

    def delete_nas_connection(self, connection_id: str) -> dict[str, Any]:
        cid = str(connection_id or "").strip()
        if not cid:
            raise ValueError("缺少 NAS 连接 ID")
        with self._lock:
            data = self._load_console_data()
            bound = [
                str(v.get("name") or v.get("id") or "")
                for v in (data.get("vaults") or [])
                if isinstance(v, dict) and v.get("source_type") == "nas" and str(v.get("nas_connection_id") or "") == cid
            ]
            if bound:
                raise ValueError(f"该服务器仍绑定知识库「{'、'.join(bound)}」，请先断开或移除对应知识库")
            conns = [c for c in self._load_nas_connections() if str(c.get("id") or "") != cid]
            self._save_nas_connections(conns)
        return {"ok": True, "status": self.get_nas_status()}

    def browse_nas(
        self,
        *,
        connection_id: str,
        remote_path: str = "/",
        client_factory: Callable[..., tuple[str, Any]] | None = None,
    ) -> dict[str, Any]:
        conn = self._get_nas_connection(connection_id)
        norm_path = _normalize_remote_nas_path(remote_path)
        factory = client_factory or create_nas_client
        proto, client = factory(
            str(conn.get("protocol") or "auto"),
            str(conn.get("base_url") or ""),
            str(conn.get("username") or ""),
            str(conn.get("password") or ""),
            insecure_tls=bool(conn.get("insecure_tls", False)),
        )
        try:
            entries = client.list_dir(norm_path)
        finally:
            client.close()
        return {
            "connection_id": str(conn["id"]),
            "protocol": proto,
            "path": norm_path,
            "entries": entries,
        }

    def connect_nas_folder(
        self,
        *,
        connection_id: str,
        remote_path: str,
        vault_name: str = "",
        vault_id: str = "",
        sync_now: bool = True,
        async_sync: bool = True,
        client_factory: Callable[..., tuple[str, Any]] | None = None,
    ) -> dict[str, Any]:
        conn = self._get_nas_connection(connection_id)
        cid = str(conn["id"])
        norm_path = _normalize_remote_nas_path(remote_path)
        leaf = norm_path.rstrip("/").split("/")[-1] if norm_path != "/" else str(conn.get("name") or "NAS")
        display_name = str(vault_name or "").strip() or f"{conn.get('name') or 'NAS'}-{leaf}"
        rt_asst = self._resolve_assistant_llm_runtime()
        cur_base = str(rt_asst.get("base_url") or "").strip().rstrip("/")
        cur_model = str(rt_asst.get("model") or "").strip()

        def _mut_register(tx: _StateTx) -> tuple[str, Path, bool]:
            vaults = list(tx.console.get("vaults") or [])
            for existing in vaults:
                if (
                    isinstance(existing, dict)
                    and existing.get("source_type") == "nas"
                    and str(existing.get("nas_connection_id") or "") == cid
                    and _normalize_remote_nas_path(str(existing.get("nas_remote_path") or "/")) == norm_path
                ):
                    return str(existing["id"]), Path(str(existing["path"])).expanduser().resolve(), False
            existing_ids = {str(v.get("id") or "") for v in vaults if isinstance(v, dict)}
            reused_vid = ""
            reused_dir: Path | None = None
            disk_taken: set[str] = set()
            if self.vaults_dir.is_dir():
                for cand in sorted(self.vaults_dir.iterdir(), key=lambda p: p.name):
                    if not cand.is_dir():
                        continue
                    try:
                        if not any(cand.iterdir()):
                            continue
                    except OSError:
                        continue
                    disk_taken.add(cand.name)
                    if cand.name in existing_ids:
                        continue
                    st_file = cand / NAS_SYNC_STATE_FILENAME
                    if not (cand / "vault.json").is_file() or not st_file.is_file():
                        continue
                    try:
                        st_raw = json.loads(st_file.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    if (
                        isinstance(st_raw, dict)
                        and str(st_raw.get("connection_id") or "") == cid
                        and _normalize_remote_nas_path(str(st_raw.get("remote_path") or "/")) == norm_path
                    ):
                        reused_vid = cand.name
                        reused_dir = cand.resolve()
                        break
            req_vid = str(vault_id or "").strip()
            taken_ids = existing_ids | disk_taken
            if reused_vid and reused_dir is not None and (not req_vid or req_vid == reused_vid):
                new_vid = reused_vid
                vdir = reused_dir
            elif req_vid and req_vid not in taken_ids:
                new_vid = req_vid
                vdir = (self.vaults_dir / new_vid).resolve()
                vdir.mkdir(parents=True, exist_ok=True)
                init_vault(vdir, layout="zh", name=display_name)
            else:
                new_vid = _slugify_vault_id(f"nas-{leaf}", taken_ids)
                vdir = (self.vaults_dir / new_vid).resolve()
                vdir.mkdir(parents=True, exist_ok=True)
                init_vault(vdir, layout="zh", name=display_name)
            vaults.append({
                "id": new_vid,
                "kind": "local",
                "source_type": "nas",
                "nas_connection_id": cid,
                "nas_protocol": str(conn.get("protocol") or "auto"),
                "nas_remote_path": norm_path,
                "storage_mode": "managed",
                "name": display_name,
                "layout": "zh",
                "path": str(vdir),
                "nas_last_synced_at": "",
                "added_at": _resolve_vault_created_at({}, vdir) or _now_iso(),
            })
            tx.console["vaults"] = vaults
            _enable_vault_in_tx(tx, new_vid, base_url=cur_base, model=cur_model)
            return new_vid, vdir, True

        vid, vpath, created = self._mutate_state(_mut_register)
        cfg_check = VaultConfig.load(vpath)
        if (cfg_check.index_root / "current.json").is_file() or (cfg_check.index_root / "bm25.sqlite").is_file():
            self.gateway.upsert_vault(vid, vpath)

        job_rec: dict[str, Any] | None = None
        sync_res: dict[str, Any] | None = None
        if sync_now:
            if async_sync and client_factory is None:
                job_rec = self.start_sync_job(vid, force=False, trigger="manual")
            else:
                factory = client_factory or create_nas_client
                _, cli = factory(
                    str(conn.get("protocol") or "auto"),
                    str(conn.get("base_url") or ""),
                    str(conn.get("username") or ""),
                    str(conn.get("password") or ""),
                    insecure_tls=bool(conn.get("insecure_tls", False)),
                )
                try:
                    sync_res = sync_nas_to_vault(
                        cli,
                        connection_id=cid,
                        remote_path=norm_path,
                        vault_name=display_name,
                        vault_dir=vpath,
                        config_dir=self.config_dir,
                    )
                finally:
                    cli.close()
                self._update_nas_vault_sync_ts(vid, str(sync_res.get("synced_at") or ""))
                self.gateway.upsert_vault(vid, vpath)
                with self._lock:
                    self._compile_plan_cache.pop(vid, None)
                    self._unsynced_cache.pop(vid, None)

        return {
            "ok": True,
            "created": created,
            "vault_id": vid,
            "name": display_name,
            "connection_id": cid,
            "remote_path": norm_path,
            "path": str(vpath),
            "job": job_rec,
            "sync_result": sync_res,
        }

    def disconnect_nas_vault(self, *, vault_id: str) -> dict[str, Any]:
        vid = str(vault_id or "").strip()
        if not vid:
            raise ValueError("缺少 vault_id")
        self.remove_vault_detailed(vid, cleanup_workspace=False)
        return {"ok": True, "vault_id": vid, "status": self.get_nas_status()}

    # ---- SVN (HTTP/HTTPS mod_dav_svn) Read-Only Multi-Connection Integration ----

    def _svn_connections_file(self) -> Path:
        return self.config_dir / "svn_connections.json"

    def _load_svn_connections(self) -> list[dict[str, Any]]:
        p = self._svn_connections_file()
        if not p.is_file():
            return []
        try:
            parsed = json.loads(p.read_text(encoding="utf-8"))
            raw = parsed.get("connections") if isinstance(parsed, dict) else []
            return [c for c in (raw or []) if isinstance(c, dict) and c.get("id")]
        except (OSError, ValueError):
            return []

    def _save_svn_connections(self, conns: list[dict[str, Any]]) -> None:
        self._svn_connections_file().parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(self._svn_connections_file(), {"version": 1, "connections": conns}, private_mode=True)

    def _get_svn_connection(self, connection_id: str) -> dict[str, Any]:
        cid = str(connection_id or "").strip()
        if not cid:
            raise ValueError("缺少 SVN 连接 ID")
        with self._lock:
            conns = self._load_svn_connections()
        for c in conns:
            if str(c.get("id") or "") == cid:
                return dict(c)
        raise SvnSyncError("未找到对应的 SVN 仓库配置，请重新添加", category="not_found")

    def _update_svn_vault_sync_meta(self, vault_id: str, synced_at: str, revision: str) -> None:
        def _mut(tx: _StateTx) -> None:
            for v in tx.console.get("vaults") or []:
                if isinstance(v, dict) and str(v.get("id") or "") == vault_id:
                    if synced_at:
                        v["svn_last_synced_at"] = synced_at
                    if revision:
                        v["svn_revision"] = revision
                    break
        self._mutate_state(_mut)

    def get_svn_status(self) -> dict[str, Any]:
        with self._lock:
            conns = self._load_svn_connections()
            data = self._load_console_data()
        vaults = [v for v in (data.get("vaults") or []) if isinstance(v, dict)]
        bound_counts: dict[str, int] = {}
        connected_vaults: list[dict[str, Any]] = []
        for v in vaults:
            if v.get("source_type") != "svn":
                continue
            cid = str(v.get("svn_connection_id") or "")
            if cid:
                bound_counts[cid] = bound_counts.get(cid, 0) + 1
            connected_vaults.append({
                "vault_id": str(v.get("id") or ""),
                "name": str(v.get("name") or v.get("id") or ""),
                "connection_id": cid,
                "remote_path": str(v.get("svn_remote_path") or ""),
                "revision": str(v.get("svn_revision") or ""),
                "last_synced_at": str(v.get("svn_last_synced_at") or ""),
            })
        public_conns = [
            {
                "id": str(c.get("id") or ""),
                "name": str(c.get("name") or c.get("repo_url") or ""),
                "repo_url": str(c.get("repo_url") or ""),
                "username": str(c.get("username") or ""),
                "has_password": bool(c.get("password")),
                "password_masked": "••••" if c.get("password") else "",
                "insecure_tls": bool(c.get("insecure_tls", False)),
                "last_revision": str(c.get("last_revision") or ""),
                "vault_count": bound_counts.get(str(c.get("id") or ""), 0),
                "updated_at": str(c.get("updated_at") or ""),
            }
            for c in conns
        ]
        return {"connections": public_conns, "connected_vaults": connected_vaults}

    def save_svn_connection(
        self,
        *,
        name: str = "",
        repo_url: str,
        username: str = "",
        password: str = "",
        insecure_tls: bool = False,
        connection_id: str = "",
        verify: bool = True,
        client_factory: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        cid = str(connection_id or "").strip()
        norm_url = normalize_svn_url(repo_url)
        uname = str(username or "").strip()
        pwd = str(password or "")
        with self._lock:
            conns = self._load_svn_connections()
            existing = next((c for c in conns if str(c.get("id") or "") == cid), None) if cid else None
            if existing is not None and not pwd:
                pwd = str(existing.get("password") or "")
        last_rev = str((existing or {}).get("last_revision") or "")
        if verify:
            cli = (
                client_factory(norm_url, uname, pwd, insecure_tls=bool(insecure_tls))
                if client_factory is not None
                else SvnDavClient(norm_url, uname, pwd, insecure_tls=bool(insecure_tls))
            )
            probe = cli.test_connection()
            last_rev = str(probe.get("revision") or last_rev)

        parsed = urlparse(norm_url)
        from urllib.parse import unquote as _url_unquote
        tail = _url_unquote(parsed.path.rstrip("/")).split("/")[-1] or (parsed.hostname or norm_url)
        display_name = str(name or "").strip() or tail
        saved_id = cid or f"svn-{secrets.token_hex(6)}"
        record = {
            "id": saved_id,
            "name": display_name,
            "repo_url": norm_url,
            "username": uname,
            "password": pwd,
            "insecure_tls": bool(insecure_tls),
            "last_revision": last_rev,
            "updated_at": _now_iso(),
        }
        with self._lock:
            conns = self._load_svn_connections()
            idx = next((i for i, c in enumerate(conns) if str(c.get("id") or "") == saved_id), -1)
            if idx >= 0:
                conns[idx] = record
            else:
                conns.append(record)
            self._save_svn_connections(conns)
        return {"ok": True, "connection_id": saved_id, "revision": last_rev, "status": self.get_svn_status()}

    def delete_svn_connection(self, connection_id: str) -> dict[str, Any]:
        cid = str(connection_id or "").strip()
        if not cid:
            raise ValueError("缺少 SVN 连接 ID")
        with self._lock:
            data = self._load_console_data()
            bound = [
                str(v.get("name") or v.get("id") or "")
                for v in (data.get("vaults") or [])
                if isinstance(v, dict) and v.get("source_type") == "svn" and str(v.get("svn_connection_id") or "") == cid
            ]
            if bound:
                raise ValueError(f"该仓库仍绑定知识库「{'、'.join(bound)}」，请先断开或移除对应知识库")
            conns = [c for c in self._load_svn_connections() if str(c.get("id") or "") != cid]
            self._save_svn_connections(conns)
        return {"ok": True, "status": self.get_svn_status()}

    def browse_svn(
        self,
        *,
        connection_id: str,
        remote_path: str = "",
        client_factory: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        conn = self._get_svn_connection(connection_id)
        clean_sub = _normalize_svn_subpath(remote_path)
        cli = (
            client_factory(
                str(conn.get("repo_url") or ""),
                str(conn.get("username") or ""),
                str(conn.get("password") or ""),
                insecure_tls=bool(conn.get("insecure_tls", False)),
            )
            if client_factory is not None
            else SvnDavClient(
                str(conn.get("repo_url") or ""),
                str(conn.get("username") or ""),
                str(conn.get("password") or ""),
                insecure_tls=bool(conn.get("insecure_tls", False)),
            )
        )
        res = cli.list_dir(clean_sub)
        return {"connection_id": str(conn["id"]), **res}

    def connect_svn_path(
        self,
        *,
        connection_id: str,
        remote_path: str = "",
        vault_name: str = "",
        vault_id: str = "",
        sync_now: bool = True,
        async_sync: bool = True,
        client_factory: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        conn = self._get_svn_connection(connection_id)
        cid = str(conn["id"])
        clean_sub = _normalize_svn_subpath(remote_path)
        leaf = clean_sub.split("/")[-1] if clean_sub else str(conn.get("name") or "SVN")
        display_name = str(vault_name or "").strip() or (f"{conn.get('name')}-{leaf}" if clean_sub else str(conn.get("name") or leaf))
        rt_asst = self._resolve_assistant_llm_runtime()
        cur_base = str(rt_asst.get("base_url") or "").strip().rstrip("/")
        cur_model = str(rt_asst.get("model") or "").strip()

        def _mut_register(tx: _StateTx) -> tuple[str, Path, bool]:
            vaults = list(tx.console.get("vaults") or [])
            for existing in vaults:
                if (
                    isinstance(existing, dict)
                    and existing.get("source_type") == "svn"
                    and str(existing.get("svn_connection_id") or "") == cid
                    and _normalize_svn_subpath(str(existing.get("svn_remote_path") or "")) == clean_sub
                ):
                    return str(existing["id"]), Path(str(existing["path"])).expanduser().resolve(), False
            existing_ids = {str(v.get("id") or "") for v in vaults if isinstance(v, dict)}
            reused_vid = ""
            reused_dir: Path | None = None
            disk_taken: set[str] = set()
            if self.vaults_dir.is_dir():
                for cand in sorted(self.vaults_dir.iterdir(), key=lambda p: p.name):
                    if not cand.is_dir():
                        continue
                    try:
                        if not any(cand.iterdir()):
                            continue
                    except OSError:
                        continue
                    disk_taken.add(cand.name)
                    if cand.name in existing_ids:
                        continue
                    st_file = cand / SVN_SYNC_STATE_FILENAME
                    if not (cand / "vault.json").is_file() or not st_file.is_file():
                        continue
                    try:
                        st_raw = json.loads(st_file.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    if (
                        isinstance(st_raw, dict)
                        and str(st_raw.get("connection_id") or "") == cid
                        and _normalize_svn_subpath(str(st_raw.get("remote_path") or "")) == clean_sub
                    ):
                        reused_vid = cand.name
                        reused_dir = cand.resolve()
                        break
            req_vid = str(vault_id or "").strip()
            taken_ids = existing_ids | disk_taken
            if reused_vid and reused_dir is not None and (not req_vid or req_vid == reused_vid):
                new_vid = reused_vid
                vdir = reused_dir
            elif req_vid and req_vid not in taken_ids:
                new_vid = req_vid
                vdir = (self.vaults_dir / new_vid).resolve()
                vdir.mkdir(parents=True, exist_ok=True)
                init_vault(vdir, layout="zh", name=display_name)
            else:
                new_vid = _slugify_vault_id(f"svn-{leaf}", taken_ids)
                vdir = (self.vaults_dir / new_vid).resolve()
                vdir.mkdir(parents=True, exist_ok=True)
                init_vault(vdir, layout="zh", name=display_name)
            vaults.append({
                "id": new_vid,
                "kind": "local",
                "source_type": "svn",
                "svn_connection_id": cid,
                "svn_remote_path": clean_sub,
                "svn_revision": str(conn.get("last_revision") or ""),
                "storage_mode": "managed",
                "name": display_name,
                "layout": "zh",
                "path": str(vdir),
                "svn_last_synced_at": "",
                "added_at": _resolve_vault_created_at({}, vdir) or _now_iso(),
            })
            tx.console["vaults"] = vaults
            _enable_vault_in_tx(tx, new_vid, base_url=cur_base, model=cur_model)
            return new_vid, vdir, True

        vid, vpath, created = self._mutate_state(_mut_register)
        cfg_check = VaultConfig.load(vpath)
        if (cfg_check.index_root / "current.json").is_file() or (cfg_check.index_root / "bm25.sqlite").is_file():
            self.gateway.upsert_vault(vid, vpath)

        job_rec: dict[str, Any] | None = None
        sync_res: dict[str, Any] | None = None
        if sync_now:
            if async_sync and client_factory is None:
                job_rec = self.start_sync_job(vid, force=False, trigger="manual")
            else:
                cli = (
                    client_factory(
                        str(conn.get("repo_url") or ""),
                        str(conn.get("username") or ""),
                        str(conn.get("password") or ""),
                        insecure_tls=bool(conn.get("insecure_tls", False)),
                    )
                    if client_factory is not None
                    else SvnDavClient(
                        str(conn.get("repo_url") or ""),
                        str(conn.get("username") or ""),
                        str(conn.get("password") or ""),
                        insecure_tls=bool(conn.get("insecure_tls", False)),
                    )
                )
                sync_res = sync_svn_to_vault(
                    cli,
                    connection_id=cid,
                    remote_path=clean_sub,
                    vault_name=display_name,
                    vault_dir=vpath,
                    config_dir=self.config_dir,
                )
                self._update_svn_vault_sync_meta(
                    vid,
                    str(sync_res.get("synced_at") or ""),
                    str(sync_res.get("revision") or ""),
                )
                self.gateway.upsert_vault(vid, vpath)
                with self._lock:
                    self._compile_plan_cache.pop(vid, None)
                    self._unsynced_cache.pop(vid, None)

        return {
            "ok": True,
            "created": created,
            "vault_id": vid,
            "name": display_name,
            "connection_id": cid,
            "remote_path": clean_sub,
            "path": str(vpath),
            "job": job_rec,
            "sync_result": sync_res,
        }

    def disconnect_svn_vault(self, *, vault_id: str) -> dict[str, Any]:
        vid = str(vault_id or "").strip()
        if not vid:
            raise ValueError("缺少 vault_id")
        self.remove_vault_detailed(vid, cleanup_workspace=False)
        return {"ok": True, "vault_id": vid, "status": self.get_svn_status()}

    # ---- Feishu / Lark Read-Only Multi-App Integration ----

    def _feishu_connections_file(self) -> Path:
        return self.config_dir / "feishu_connections.json"

    def _load_feishu_connections(self) -> list[dict[str, Any]]:
        p = self._feishu_connections_file()
        if not p.is_file():
            return []
        try:
            parsed = json.loads(p.read_text(encoding="utf-8"))
            raw = parsed.get("connections") if isinstance(parsed, dict) else []
            return [c for c in (raw or []) if isinstance(c, dict) and c.get("id")]
        except (OSError, ValueError):
            return []

    def _save_feishu_connections(self, conns: list[dict[str, Any]]) -> None:
        self._feishu_connections_file().parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(self._feishu_connections_file(), {"version": 1, "connections": conns}, private_mode=True)

    def _get_feishu_connection(self, connection_id: str) -> dict[str, Any]:
        cid = str(connection_id or "").strip()
        if not cid:
            raise ValueError("缺少飞书应用连接 ID")
        with self._lock:
            conns = self._load_feishu_connections()
        for c in conns:
            if str(c.get("id") or "") == cid:
                return dict(c)
        raise FeishuSyncError("未找到对应的飞书应用配置，请重新添加", category="not_found")

    def _get_feishu_token_lock(self, connection_id: str) -> threading.Lock:
        with self._lock:
            lk = self._feishu_token_locks.get(connection_id)
            if lk is None:
                lk = threading.Lock()
                self._feishu_token_locks[connection_id] = lk
            return lk

    def _persist_feishu_rotated_token(
        self,
        connection_id: str,
        access_token: str,
        refresh_token: str,
        expires_at: float,
    ) -> None:
        with self._lock:
            conns = self._load_feishu_connections()
            for c in conns:
                if str(c.get("id") or "") == connection_id:
                    c["user_access_token"] = access_token
                    c["refresh_token"] = refresh_token
                    c["user_token_expires_at"] = float(expires_at)
                    c["auth_mode"] = "user"
                    c["updated_at"] = _now_iso()
                    self._save_feishu_connections(conns)
                    break

    def _make_feishu_client(
        self,
        connection_id: str,
        *,
        client_factory: Callable[..., Any] | None = None,
    ) -> FeishuClient:
        conn = self._get_feishu_connection(connection_id)
        cid = str(conn["id"])
        lock = self._get_feishu_token_lock(cid)

        def _on_rotated(at: str, rt: str, exp: float) -> None:
            self._persist_feishu_rotated_token(cid, at, rt, exp)

        if client_factory is not None:
            return client_factory(
                str(conn.get("app_id") or ""),
                str(conn.get("app_secret") or ""),
                domain=str(conn.get("domain") or "feishu"),
                user_access_token=str(conn.get("user_access_token") or ""),
                refresh_token=str(conn.get("refresh_token") or ""),
                user_token_expires_at=float(conn.get("user_token_expires_at") or 0.0),
                token_lock=lock,
                on_token_rotated=_on_rotated,
            )
        return FeishuClient(
            str(conn.get("app_id") or ""),
            str(conn.get("app_secret") or ""),
            domain=str(conn.get("domain") or "feishu"),
            user_access_token=str(conn.get("user_access_token") or ""),
            refresh_token=str(conn.get("refresh_token") or ""),
            user_token_expires_at=float(conn.get("user_token_expires_at") or 0.0),
            token_lock=lock,
            on_token_rotated=_on_rotated,
        )

    def _update_feishu_vault_sync_ts(self, vault_id: str, synced_at: str) -> None:
        if not synced_at:
            return

        def _mut(tx: _StateTx) -> None:
            for v in tx.console.get("vaults") or []:
                if isinstance(v, dict) and str(v.get("id") or "") == vault_id:
                    v["feishu_last_synced_at"] = synced_at
                    break

        self._mutate_state(_mut)

    def get_feishu_status(self, *, redirect_uri: str = "") -> dict[str, Any]:
        with self._lock:
            conns = self._load_feishu_connections()
            data = self._load_console_data()
        vaults = [v for v in (data.get("vaults") or []) if isinstance(v, dict)]
        bound_counts: dict[str, int] = {}
        connected_vaults: list[dict[str, Any]] = []
        for v in vaults:
            if v.get("source_type") != "feishu":
                continue
            cid = str(v.get("feishu_connection_id") or "")
            if cid:
                bound_counts[cid] = bound_counts.get(cid, 0) + 1
            connected_vaults.append({
                "vault_id": str(v.get("id") or ""),
                "name": str(v.get("name") or v.get("id") or ""),
                "connection_id": cid,
                "space_id": str(v.get("feishu_space_id") or ""),
                "node_token": str(v.get("feishu_node_token") or ""),
                "last_synced_at": str(v.get("feishu_last_synced_at") or ""),
            })
        public_conns = [
            {
                "id": str(c.get("id") or ""),
                "name": str(c.get("name") or _mask_app_id(str(c.get("app_id") or ""))),
                "domain": normalize_feishu_domain(str(c.get("domain") or "feishu")),
                "app_id_masked": _mask_app_id(str(c.get("app_id") or "")),
                "has_secret": bool(c.get("app_secret")),
                "has_user_auth": bool(c.get("user_access_token") or c.get("refresh_token")),
                "auth_mode": "user" if (c.get("user_access_token") or c.get("refresh_token")) else "tenant",
                "user_name": str(c.get("user_name") or ""),
                "vault_count": bound_counts.get(str(c.get("id") or ""), 0),
                "updated_at": str(c.get("updated_at") or ""),
            }
            for c in conns
        ]
        return {
            "connections": public_conns,
            "connected_vaults": connected_vaults,
            "redirect_uri": str(redirect_uri or ""),
        }

    def save_feishu_connection(
        self,
        *,
        name: str = "",
        domain: str = "feishu",
        app_id: str = "",
        app_secret: str = "",
        connection_id: str = "",
        verify: bool = True,
        client_factory: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        cid = str(connection_id or "").strip()
        dom = normalize_feishu_domain(domain)
        aid = str(app_id or "").strip()
        asec = str(app_secret or "").strip()
        with self._lock:
            conns = self._load_feishu_connections()
            existing = next((c for c in conns if str(c.get("id") or "") == cid), None) if cid else None
            if existing is not None:
                if not aid:
                    aid = str(existing.get("app_id") or "")
                if not asec:
                    asec = str(existing.get("app_secret") or "")
        if not aid or not asec:
            raise ValueError("请填写完整的 App ID 与 App Secret")

        warning = ""
        if verify:
            cli = (
                client_factory(aid, asec, domain=dom)
                if client_factory is not None
                else FeishuClient(aid, asec, domain=dom)
            )
            probe = cli.test_connection()
            warning = str(probe.get("warning") or "")

        saved_id = cid or f"feishu-{secrets.token_hex(6)}"
        display_name = str(name or "").strip() or f"{'Lark' if dom == 'lark' else '飞书'}应用 ({aid[:6]})"
        record = {
            "id": saved_id,
            "name": display_name,
            "domain": dom,
            "app_id": aid,
            "app_secret": asec,
            "auth_mode": str((existing or {}).get("auth_mode") or "tenant"),
            "user_name": str((existing or {}).get("user_name") or ""),
            "user_open_id": str((existing or {}).get("user_open_id") or ""),
            "user_access_token": str((existing or {}).get("user_access_token") or ""),
            "refresh_token": str((existing or {}).get("refresh_token") or ""),
            "user_token_expires_at": float((existing or {}).get("user_token_expires_at") or 0.0),
            "updated_at": _now_iso(),
        }
        if existing is not None and (aid != existing.get("app_id") or dom != existing.get("domain")):
            # Changing app ID or domain invalidates prior user OAuth tokens
            record["auth_mode"] = "tenant"
            record["user_name"] = ""
            record["user_open_id"] = ""
            record["user_access_token"] = ""
            record["refresh_token"] = ""
            record["user_token_expires_at"] = 0.0
        with self._lock:
            conns = self._load_feishu_connections()
            idx = next((i for i, c in enumerate(conns) if str(c.get("id") or "") == saved_id), -1)
            if idx >= 0:
                conns[idx] = record
            else:
                conns.append(record)
            self._save_feishu_connections(conns)
        return {
            "ok": True,
            "connection_id": saved_id,
            "warning": warning,
            "status": self.get_feishu_status(),
        }

    def delete_feishu_connection(self, connection_id: str) -> dict[str, Any]:
        cid = str(connection_id or "").strip()
        if not cid:
            raise ValueError("缺少飞书应用连接 ID")
        with self._lock:
            data = self._load_console_data()
            bound = [
                str(v.get("name") or v.get("id") or "")
                for v in (data.get("vaults") or [])
                if isinstance(v, dict)
                and v.get("source_type") == "feishu"
                and str(v.get("feishu_connection_id") or "") == cid
            ]
            if bound:
                raise ValueError(f"该飞书应用仍绑定知识库「{'、'.join(bound)}」，请先断开或移除对应知识库")
            conns = [c for c in self._load_feishu_connections() if str(c.get("id") or "") != cid]
            self._save_feishu_connections(conns)
            self._feishu_token_locks.pop(cid, None)
        return {"ok": True, "status": self.get_feishu_status()}

    def clear_feishu_user_auth(self, connection_id: str) -> dict[str, Any]:
        cid = str(connection_id or "").strip()
        if not cid:
            raise ValueError("缺少飞书应用连接 ID")
        with self._lock:
            conns = self._load_feishu_connections()
            found = False
            for c in conns:
                if str(c.get("id") or "") == cid:
                    c["auth_mode"] = "tenant"
                    c["user_name"] = ""
                    c["user_open_id"] = ""
                    c["user_access_token"] = ""
                    c["refresh_token"] = ""
                    c["user_token_expires_at"] = 0.0
                    c["updated_at"] = _now_iso()
                    found = True
                    break
            if not found:
                raise FeishuSyncError("未找到对应的飞书应用配置", category="not_found")
            self._save_feishu_connections(conns)
        return {"ok": True, "status": self.get_feishu_status()}

    def start_feishu_oauth(
        self,
        *,
        connection_id: str,
        redirect_uri: str,
        client_factory: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        cid = str(connection_id or "").strip()
        redir = str(redirect_uri or "").strip()
        if not redir:
            raise ValueError("缺少 OAuth 回调地址 redirect_uri")
        cli = self._make_feishu_client(cid, client_factory=client_factory)
        st_tok = secrets.token_urlsafe(24)
        now = time.time()
        with self._lock:
            # Prune expired states opportunistically
            expired = [k for k, v in self._feishu_oauth_states.items() if float(v.get("expires_at") or 0) < now]
            for k in expired:
                self._feishu_oauth_states.pop(k, None)
            self._feishu_oauth_states[st_tok] = {
                "connection_id": cid,
                "redirect_uri": redir,
                "expires_at": now + 300.0,
            }
        auth_url = cli.build_oauth_authorize_url(redir, st_tok)
        return {"ok": True, "authorize_url": auth_url, "state": st_tok, "redirect_uri": redir}

    def complete_feishu_oauth(
        self,
        state: str,
        code: str,
        *,
        client_factory: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        st_tok = str(state or "").strip()
        auth_code = str(code or "").strip()
        if not st_tok or not auth_code:
            raise FeishuSyncError("缺少授权 state 或 code", category="auth")
        with self._lock:
            entry = self._feishu_oauth_states.pop(st_tok, None)
        if not entry or float(entry.get("expires_at") or 0) < time.time():
            raise FeishuSyncError("授权会话已失效或已被使用，请重新发起授权", category="auth")
        cid = str(entry["connection_id"])
        redir = str(entry["redirect_uri"])
        cli = self._make_feishu_client(cid, client_factory=client_factory)
        tok_res = cli.exchange_oauth_code(auth_code, redir)
        with self._lock:
            conns = self._load_feishu_connections()
            for c in conns:
                if str(c.get("id") or "") == cid:
                    c["auth_mode"] = "user"
                    c["user_access_token"] = str(tok_res["access_token"])
                    c["refresh_token"] = str(tok_res["refresh_token"])
                    c["user_token_expires_at"] = float(tok_res["expires_at"])
                    c["user_name"] = str(tok_res.get("user_name") or "")
                    c["user_open_id"] = str(tok_res.get("user_open_id") or "")
                    c["updated_at"] = _now_iso()
                    self._save_feishu_connections(conns)
                    break
        return {
            "ok": True,
            "connection_id": cid,
            "user_name": str(tok_res.get("user_name") or ""),
        }

    def list_feishu_spaces(
        self,
        *,
        connection_id: str,
        client_factory: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        cli = self._make_feishu_client(connection_id, client_factory=client_factory)
        spaces = cli.list_spaces()
        return {"connection_id": connection_id, "spaces": spaces}

    def browse_feishu_nodes(
        self,
        *,
        connection_id: str,
        space_id: str,
        parent_node_token: str = "",
        client_factory: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        sid = str(space_id or "").strip()
        if not sid:
            raise ValueError("缺少 space_id")
        cli = self._make_feishu_client(connection_id, client_factory=client_factory)
        nodes = cli.list_nodes(sid, str(parent_node_token or "").strip())
        return {"connection_id": connection_id, "space_id": sid, "parent_node_token": parent_node_token, "nodes": nodes}

    def resolve_feishu_url(
        self,
        *,
        connection_id: str,
        url_or_token: str,
        client_factory: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        tok = parse_feishu_wiki_token(url_or_token)
        cli = self._make_feishu_client(connection_id, client_factory=client_factory)
        node = cli.get_node(tok)
        return {"connection_id": connection_id, "node": node}

    def connect_feishu_space(
        self,
        *,
        connection_id: str,
        space_id: str,
        node_token: str = "",
        vault_name: str = "",
        vault_id: str = "",
        sync_now: bool = True,
        async_sync: bool = True,
        client_factory: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        conn = self._get_feishu_connection(connection_id)
        cid = str(conn["id"])
        sid = str(space_id or "").strip()
        ntok = str(node_token or "").strip()
        if not sid:
            raise ValueError("缺少飞书知识空间 space_id")
        display_name = str(vault_name or "").strip() or (f"飞书-{ntok[:6]}" if ntok else f"飞书-{sid[:8]}")
        rt_asst = self._resolve_assistant_llm_runtime()
        cur_base = str(rt_asst.get("base_url") or "").strip().rstrip("/")
        cur_model = str(rt_asst.get("model") or "").strip()

        def _mut_register(tx: _StateTx) -> tuple[str, Path, bool]:
            vaults = list(tx.console.get("vaults") or [])
            for existing in vaults:
                if (
                    isinstance(existing, dict)
                    and existing.get("source_type") == "feishu"
                    and str(existing.get("feishu_connection_id") or "") == cid
                    and str(existing.get("feishu_space_id") or "") == sid
                    and str(existing.get("feishu_node_token") or "") == ntok
                ):
                    return str(existing["id"]), Path(str(existing["path"])).expanduser().resolve(), False
            existing_ids = {str(v.get("id") or "") for v in vaults if isinstance(v, dict)}
            reused_vid = ""
            reused_dir: Path | None = None
            disk_taken: set[str] = set()
            if self.vaults_dir.is_dir():
                for cand in sorted(self.vaults_dir.iterdir(), key=lambda p: p.name):
                    if not cand.is_dir():
                        continue
                    try:
                        if not any(cand.iterdir()):
                            continue
                    except OSError:
                        continue
                    disk_taken.add(cand.name)
                    if cand.name in existing_ids:
                        continue
                    st_file = cand / FEISHU_SYNC_STATE_FILENAME
                    if not (cand / "vault.json").is_file() or not st_file.is_file():
                        continue
                    try:
                        st_raw = json.loads(st_file.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    if (
                        isinstance(st_raw, dict)
                        and str(st_raw.get("connection_id") or "") == cid
                        and str(st_raw.get("space_id") or "") == sid
                        and str(st_raw.get("root_node_token") or "") == ntok
                    ):
                        reused_vid = cand.name
                        reused_dir = cand.resolve()
                        break
            req_vid = str(vault_id or "").strip()
            taken_ids = existing_ids | disk_taken
            if reused_vid and reused_dir is not None and (not req_vid or req_vid == reused_vid):
                new_vid = reused_vid
                vdir = reused_dir
            elif req_vid and req_vid not in taken_ids:
                new_vid = req_vid
                vdir = (self.vaults_dir / new_vid).resolve()
                vdir.mkdir(parents=True, exist_ok=True)
                init_vault(vdir, layout="zh", name=display_name)
            else:
                new_vid = _slugify_vault_id(f"feishu-{display_name}", taken_ids)
                vdir = (self.vaults_dir / new_vid).resolve()
                vdir.mkdir(parents=True, exist_ok=True)
                init_vault(vdir, layout="zh", name=display_name)
            vaults.append({
                "id": new_vid,
                "kind": "local",
                "source_type": "feishu",
                "feishu_connection_id": cid,
                "feishu_space_id": sid,
                "feishu_node_token": ntok,
                "storage_mode": "managed",
                "name": display_name,
                "layout": "zh",
                "path": str(vdir),
                "feishu_last_synced_at": "",
                "added_at": _resolve_vault_created_at({}, vdir) or _now_iso(),
            })
            tx.console["vaults"] = vaults
            _enable_vault_in_tx(tx, new_vid, base_url=cur_base, model=cur_model)
            return new_vid, vdir, True

        vid, vpath, created = self._mutate_state(_mut_register)
        cfg_check = VaultConfig.load(vpath)
        if (cfg_check.index_root / "current.json").is_file() or (cfg_check.index_root / "bm25.sqlite").is_file():
            self.gateway.upsert_vault(vid, vpath)

        job_rec: dict[str, Any] | None = None
        sync_res: dict[str, Any] | None = None
        if sync_now:
            if async_sync and client_factory is None:
                job_rec = self.start_sync_job(vid, force=False, trigger="manual")
            else:
                cli = self._make_feishu_client(cid, client_factory=client_factory)
                sync_res = sync_feishu_to_vault(
                    cli,
                    connection_id=cid,
                    space_id=sid,
                    root_node_token=ntok,
                    vault_name=display_name,
                    vault_dir=vpath,
                    config_dir=self.config_dir,
                )
                self._update_feishu_vault_sync_ts(vid, str(sync_res.get("synced_at") or ""))
                self.gateway.upsert_vault(vid, vpath)
                with self._lock:
                    self._compile_plan_cache.pop(vid, None)
                    self._unsynced_cache.pop(vid, None)

        return {
            "ok": True,
            "created": created,
            "vault_id": vid,
            "name": display_name,
            "connection_id": cid,
            "space_id": sid,
            "node_token": ntok,
            "path": str(vpath),
            "job": job_rec,
            "sync_result": sync_res,
        }

    def disconnect_feishu_vault(self, *, vault_id: str) -> dict[str, Any]:
        vid = str(vault_id or "").strip()
        if not vid:
            raise ValueError("缺少 vault_id")
        self.remove_vault_detailed(vid, cleanup_workspace=False)
        return {"ok": True, "vault_id": vid, "status": self.get_feishu_status()}

    @staticmethod
    def _safe_qr_data_uri(url: str) -> str:
        raw = str(url or "").strip()
        if not raw:
            return ""
        try:
            return render_qr_svg_data_uri(raw)
        except Exception:
            return ""

    @staticmethod
    def _public_feishu_qr_snapshot(sess: dict[str, Any]) -> dict[str, Any]:
        return {
            "session_id": str(sess.get("session_id") or ""),
            "mode": str(sess.get("mode") or "full"),
            "state": str(sess.get("state") or "failed"),
            "step": int(sess.get("step") or 1),
            "total_steps": int(sess.get("total_steps") or 2),
            "domain": str(sess.get("domain") or "feishu"),
            "verification_uri": str(sess.get("verification_uri") or ""),
            "user_code": str(sess.get("user_code") or ""),
            "qr_svg_data_uri": str(sess.get("qr_svg_data_uri") or ""),
            "connection_id": str(sess.get("connection_id") or ""),
            "user_name": str(sess.get("user_name") or ""),
            "message": str(sess.get("message") or ""),
            "error": str(sess.get("error") or ""),
        }

    def start_feishu_qr_login(
        self,
        *,
        domain: str = "feishu",
        connection_id: str = "",
        accounts_base_override: str = "",
        api_base_override: str = "",
        poll_interval_override: float | None = None,
    ) -> dict[str, Any]:
        cid_req = str(connection_id or "").strip()
        dom = normalize_feishu_domain(domain)
        cancel_ev = threading.Event()
        sid = f"fsqr-{secrets.token_hex(8)}"

        # Cancel any prior active QR sessions so stale poll threads exit immediately.
        with self._lock:
            for old in self._feishu_qr_sessions.values():
                if old.get("state") in ("awaiting_app_scan", "awaiting_user_scan"):
                    old["state"] = "cancelled"
                    ev = old.get("cancel_event")
                    if isinstance(ev, threading.Event):
                        ev.set()
            # Keep dict small
            if len(self._feishu_qr_sessions) > 12:
                oldest = list(self._feishu_qr_sessions.keys())[: len(self._feishu_qr_sessions) - 8]
                for k in oldest:
                    self._feishu_qr_sessions.pop(k, None)

        if cid_req:
            conn = self._get_feishu_connection(cid_req)
            dom = normalize_feishu_domain(str(conn.get("domain") or dom))
            app_id = str(conn.get("app_id") or "")
            app_secret = str(conn.get("app_secret") or "")
            dev = start_feishu_device_authorization(
                app_id,
                app_secret,
                domain=dom,
                accounts_base_override=accounts_base_override,
            )
            sess: dict[str, Any] = {
                "session_id": sid,
                "mode": "user_only",
                "state": "awaiting_user_scan",
                "step": 1,
                "total_steps": 1,
                "domain": dom,
                "verification_uri": str(dev["verification_uri_complete"]),
                "user_code": str(dev.get("user_code") or ""),
                "qr_svg_data_uri": self._safe_qr_data_uri(str(dev["verification_uri_complete"])),
                "connection_id": cid_req,
                "user_name": "",
                "message": "请使用飞书 App 扫码或打开链接授权只读访问你的知识库",
                "error": "",
                "cancel_event": cancel_ev,
            }
            with self._lock:
                self._feishu_qr_sessions[sid] = sess
            t = threading.Thread(
                target=self._run_feishu_qr_poll,
                kwargs={
                    "session_id": sid,
                    "mode": "user_only",
                    "domain": dom,
                    "cancel_event": cancel_ev,
                    "existing_conn_id": cid_req,
                    "existing_app_id": app_id,
                    "existing_app_secret": app_secret,
                    "initial_dev": dev,
                    "accounts_base_override": accounts_base_override,
                    "api_base_override": api_base_override,
                    "poll_interval_override": poll_interval_override,
                },
                daemon=True,
            )
            t.start()
            return self._public_feishu_qr_snapshot(sess)

        reg = start_feishu_app_registration(
            domain=dom,
            accounts_base_override=accounts_base_override,
        )
        sess = {
            "session_id": sid,
            "mode": "full",
            "state": "awaiting_app_scan",
            "step": 1,
            "total_steps": 2,
            "domain": dom,
            "verification_uri": str(reg["verification_uri_complete"]),
            "user_code": str(reg.get("user_code") or ""),
            "qr_svg_data_uri": self._safe_qr_data_uri(str(reg["verification_uri_complete"])),
            "connection_id": "",
            "user_name": "",
            "message": "第 1 步：请用飞书扫码自动创建个人只读应用（无需手动配置开放平台）",
            "error": "",
            "cancel_event": cancel_ev,
        }
        with self._lock:
            self._feishu_qr_sessions[sid] = sess
        t = threading.Thread(
            target=self._run_feishu_qr_poll,
            kwargs={
                "session_id": sid,
                "mode": "full",
                "domain": dom,
                "cancel_event": cancel_ev,
                "initial_reg": reg,
                "accounts_base_override": accounts_base_override,
                "api_base_override": api_base_override,
                "poll_interval_override": poll_interval_override,
            },
            daemon=True,
        )
        t.start()
        return self._public_feishu_qr_snapshot(sess)

    def _run_feishu_qr_poll(
        self,
        *,
        session_id: str,
        mode: str,
        domain: str,
        cancel_event: threading.Event,
        initial_reg: dict[str, Any] | None = None,
        initial_dev: dict[str, Any] | None = None,
        existing_conn_id: str = "",
        existing_app_id: str = "",
        existing_app_secret: str = "",
        accounts_base_override: str = "",
        api_base_override: str = "",
        poll_interval_override: float | None = None,
    ) -> None:
        def _update(**fields: Any) -> None:
            with self._lock:
                cur = self._feishu_qr_sessions.get(session_id)
                if cur is not None and not cancel_event.is_set():
                    cur.update(fields)

        conn_id = existing_conn_id
        app_id = existing_app_id
        app_secret = existing_app_secret
        cur_domain = normalize_feishu_domain(domain)
        dev = initial_dev

        try:
            # Stage 1: App Registration
            if mode == "full" and initial_reg is not None:
                reg_code = str(initial_reg["device_code"])
                interval = float(poll_interval_override) if poll_interval_override is not None else float(initial_reg.get("interval") or 5)
                deadline = time.monotonic() + float(initial_reg.get("expires_in") or 600)
                switched_brand = False
                reg_ok = False
                while time.monotonic() < deadline:
                    if cancel_event.wait(timeout=max(0.05, interval)):
                        return
                    try:
                        res = poll_feishu_app_registration(
                            reg_code,
                            domain=cur_domain,
                            accounts_base_override=accounts_base_override,
                        )
                    except FeishuSyncError:
                        interval = min(interval + 1.0, 60.0)
                        continue
                    st = res.get("status")
                    if st == "switch_brand" and not switched_brand:
                        cur_domain = normalize_feishu_domain(str(res.get("tenant_brand") or cur_domain))
                        switched_brand = True
                        _update(domain=cur_domain)
                        interval = 0.05 if poll_interval_override is None else float(poll_interval_override)
                        continue
                    if st == "slow_down":
                        interval = min(interval + 5.0, 60.0)
                        continue
                    if st == "pending":
                        continue
                    if st == "ok":
                        app_id = str(res["client_id"])
                        app_secret = str(res["client_secret"])
                        cur_domain = normalize_feishu_domain(str(res.get("tenant_brand") or cur_domain))
                        saved = self.save_feishu_connection(
                            name=f"{'Lark' if cur_domain == 'lark' else '飞书'}扫码应用",
                            domain=cur_domain,
                            app_id=app_id,
                            app_secret=app_secret,
                            verify=False,
                        )
                        conn_id = str(saved["connection_id"])
                        reg_ok = True
                        break
                    _update(state="failed", error=str(res.get("message") or "扫码创建飞书应用失败"))
                    return

                if not reg_ok:
                    _update(state="failed", error="扫码创建飞书应用超时，请重新生成二维码")
                    return

                # Transition to Stage 2: Device Authorization for user_access_token
                try:
                    dev = start_feishu_device_authorization(
                        app_id,
                        app_secret,
                        domain=cur_domain,
                        accounts_base_override=accounts_base_override,
                    )
                except Exception as exc:
                    _update(
                        connection_id=conn_id,
                        state="failed",
                        error=f"应用已自动创建，但发起账号授权失败（可在列表中点击「扫码授权个人账号」重试）：{exc}",
                    )
                    return

                _update(
                    state="awaiting_user_scan",
                    step=2,
                    total_steps=2,
                    domain=cur_domain,
                    connection_id=conn_id,
                    verification_uri=str(dev["verification_uri_complete"]),
                    user_code=str(dev.get("user_code") or ""),
                    qr_svg_data_uri=self._safe_qr_data_uri(str(dev["verification_uri_complete"])),
                    message="第 1 步已完成！请再扫一次二维码，授权只读访问你的飞书知识库",
                    error="",
                )

            # Stage 2: Device Authorization Token Polling
            if dev is None:
                _update(state="failed", error="未获取到授权设备码")
                return
            dev_code = str(dev["device_code"])
            interval = float(poll_interval_override) if poll_interval_override is not None else float(dev.get("interval") or 5)
            deadline = time.monotonic() + float(dev.get("expires_in") or 240)
            while time.monotonic() < deadline:
                if cancel_event.wait(timeout=max(0.05, interval)):
                    return
                try:
                    res = poll_feishu_device_token(
                        app_id,
                        app_secret,
                        dev_code,
                        domain=cur_domain,
                        accounts_base_override=accounts_base_override,
                    )
                except FeishuSyncError:
                    interval = min(interval + 1.0, 60.0)
                    continue
                st = res.get("status")
                if st == "slow_down":
                    interval = min(interval + 5.0, 60.0)
                    continue
                if st == "pending":
                    continue
                if st == "ok":
                    access_token = str(res["access_token"])
                    refresh_token = str(res.get("refresh_token") or "")
                    expires_at = time.time() + int(res.get("expires_in") or 7200)
                    user_name = ""
                    user_open_id = ""
                    try:
                        cli_info = FeishuClient(
                            app_id,
                            app_secret,
                            domain=cur_domain,
                            user_access_token=access_token,
                            refresh_token=refresh_token,
                            user_token_expires_at=expires_at,
                            api_base_override=api_base_override,
                        )
                        uinfo = cli_info._request_json("GET", "/open-apis/authen/v1/user_info", auth=True)
                        ud = uinfo.get("data") if isinstance(uinfo.get("data"), dict) else {}
                        user_name = str(ud.get("name") or ud.get("en_name") or "").strip()
                        user_open_id = str(ud.get("open_id") or "").strip()
                    except Exception:
                        pass
                    with self._lock:
                        conns = self._load_feishu_connections()
                        for c in conns:
                            if str(c.get("id") or "") == conn_id:
                                c["auth_mode"] = "user"
                                c["user_access_token"] = access_token
                                c["refresh_token"] = refresh_token
                                c["user_token_expires_at"] = expires_at
                                c["user_name"] = user_name
                                c["user_open_id"] = user_open_id
                                if user_name and str(c.get("name") or "").endswith("扫码应用"):
                                    c["name"] = f"{user_name}的{'Lark' if cur_domain == 'lark' else '飞书'}"
                                c["updated_at"] = _now_iso()
                                self._save_feishu_connections(conns)
                                break
                    _update(
                        state="succeeded",
                        connection_id=conn_id,
                        user_name=user_name,
                        qr_svg_data_uri="",
                        message=f"已成功连接飞书账号{f'「{user_name}」' if user_name else ''}",
                        error="",
                    )
                    return
                _update(state="failed", connection_id=conn_id, error=str(res.get("message") or "飞书账号授权失败"))
                return

            _update(state="failed", connection_id=conn_id, error="飞书账号授权超时，请重新扫码")
        except Exception as exc:
            _update(state="failed", connection_id=conn_id, error=str(exc))

    def get_feishu_qr_login_status(self, session_id: str) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        with self._lock:
            sess = self._feishu_qr_sessions.get(sid)
            if sess is None:
                raise KeyError("未找到飞书扫码会话，请重新发起")
            snap = self._public_feishu_qr_snapshot(sess)
        if snap["state"] == "succeeded":
            snap["status"] = self.get_feishu_status()
        return snap

    def cancel_feishu_qr_login(self, session_id: str = "") -> dict[str, Any]:
        sid = str(session_id or "").strip()
        cancelled = 0
        with self._lock:
            targets = [self._feishu_qr_sessions[sid]] if sid and sid in self._feishu_qr_sessions else list(self._feishu_qr_sessions.values())
            for sess in targets:
                if sess.get("state") in ("awaiting_app_scan", "awaiting_user_scan"):
                    sess["state"] = "cancelled"
                    ev = sess.get("cancel_event")
                    if isinstance(ev, threading.Event):
                        ev.set()
                    cancelled += 1
        return {"ok": True, "cancelled": cancelled}

    # ---- DingTalk (dws-cli) Read-Only Integration ----

    def _get_dingtalk_config(self) -> dict[str, Any]:
        with self._lock:
            data = self._load_console_data()
        raw = data.get("dingtalk")
        return dict(raw) if isinstance(raw, dict) else {}

    def _apply_dingtalk_config_updates(cur: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
        for k in (
            "active_profile",
            "corp_id",
            "corp_name",
            "user_name",
            "region",
            "installed_bin_path",
            "auto_sync_interval",
            "auto_sync_schedule_updated_at",
            "auto_sync_last_run_at",
            "auto_sync_last_error",
        ):
            if k in updates:
                cur[k] = str(updates[k] or "").strip()
        if "dingtalk_auth_epoch" in updates and updates["dingtalk_auth_epoch"] is not None:
            cur["dingtalk_auth_epoch"] = max(0, int(updates["dingtalk_auth_epoch"]))
        if "auto_sync_auth_required" in updates:
            cur["auto_sync_auth_required"] = bool(updates["auto_sync_auth_required"])
        return cur

    def _update_dingtalk_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        def _mut(tx: _StateTx) -> dict[str, Any]:
            cur = dict(tx.console.get("dingtalk") or {}) if isinstance(tx.console.get("dingtalk"), dict) else {}
            ConsoleState._apply_dingtalk_config_updates(cur, updates)
            tx.console["dingtalk"] = cur
            return cur

        return self._mutate_state(_mut)

    def _update_dingtalk_config_if_epoch(
        self,
        updates: dict[str, Any],
        *,
        expected_auth_epoch: int,
        allow_logout_clear: bool = False,
    ) -> tuple[bool, dict[str, Any]]:
        """Atomically persist DingTalk auth config only when authoritative `.dws.login.json` matches epoch/state.

        Strict DAG lock order: ``Console._lock -> state_lock_file -> .dws.login.lock``.
        """
        exp_epoch = max(0, int(expected_auth_epoch))

        def _mut(tx: _StateTx) -> tuple[bool, dict[str, Any]]:
            cur = dict(tx.console.get("dingtalk") or {}) if isinstance(tx.console.get("dingtalk"), dict) else {}
            disk = read_auth_state(self.dws_bin.dws_cfg_dir)
            disk_epoch = int(disk.get("auth_epoch") or 0)
            disk_state = str(disk.get("state") or "ACTIVE")
            disk_revoked = {str(p).strip() for p in (disk.get("revoked_profiles") or []) if str(p).strip()}
            stored_epoch = int(cur.get("dingtalk_auth_epoch") or 0)
            if exp_epoch != disk_epoch or disk_epoch < stored_epoch:
                tx.save_console = False
                return False, cur
            if "active_profile" in updates:
                target_prof = str(updates.get("active_profile") or "").strip()
                if target_prof:
                    if disk_state not in {"ACTIVE", "LOGOUT_PARTIAL"} or target_prof in disk_revoked:
                        tx.save_console = False
                        return False, cur
                else:
                    cur_active = str(cur.get("active_profile") or "").strip()
                    if not (allow_logout_clear or disk_state == "LOGGED_OUT" or cur_active in disk_revoked):
                        tx.save_console = False
                        return False, cur
            ConsoleState._apply_dingtalk_config_updates(cur, updates)
            cur["dingtalk_auth_epoch"] = disk_epoch
            tx.console["dingtalk"] = cur
            return True, cur

        return self._mutate_state(_mut)

    def _start_dingtalk_scheduler(self) -> None:
        with self._job_lock:
            if self._closed or (self._dt_sched_thread is not None and self._dt_sched_thread.is_alive()):
                return
            t = threading.Thread(
                target=self._dingtalk_scheduler_loop,
                name="wctx-dingtalk-scheduler",
                daemon=True,
            )
            self._dt_sched_thread = t
            t.start()

    def _wake_dingtalk_scheduler(self) -> None:
        self._dt_sched_wake.set()

    def set_dingtalk_auto_sync(self, interval: str) -> dict[str, Any]:
        norm = normalize_dingtalk_sync_interval(interval, strict=True)
        self._update_dingtalk_config(
            {
                "auto_sync_interval": norm,
                "auto_sync_schedule_updated_at": _now_iso() if norm != "off" else "",
                "auto_sync_last_error": "",
                "auto_sync_auth_required": False,
            }
        )
        with self._job_lock:
            self._dt_sched_backoff_until.clear()
            self._dt_sched_fail_streak.clear()
        return self.get_dingtalk_status()

    def update_dingtalk_chat_lookback(
        self,
        vault_id: str,
        days: Any,
        *,
        resync: bool = True,
    ) -> dict[str, Any]:
        vid = str(vault_id or "").strip()
        if not vid:
            raise ValueError("缺少 vault_id")
        if days is None or days == "":
            raise ValueError("请指定回溯天数（1-365）")
        eff_days = _normalize_chat_lookback_days(days, default=7)

        def _mut(tx: _StateTx) -> bool:
            for v in tx.console.get("vaults") or []:
                if isinstance(v, dict) and str(v.get("id") or "") == vid:
                    if str(v.get("source_type") or "") != "dingtalk_chat":
                        raise ValueError("仅钉钉群聊知识库支持设置回溯天数")
                    filt = dict(v.get("dingtalk_filter") or {}) if isinstance(v.get("dingtalk_filter"), dict) else {}
                    filt["days"] = eff_days
                    v["dingtalk_filter"] = filt
                    return True
            raise ValueError(f"未找到知识库 '{vid}'")

        self._mutate_state(_mut)
        job = self.start_sync_job(vid, force=True, trigger="manual") if resync else None
        return {
            "ok": True,
            "vault_id": vid,
            "days": eff_days,
            "job": job,
            "status": self.get_dingtalk_status(),
        }

    def trigger_dingtalk_sync_all(self, *, force: bool = False) -> dict[str, Any]:
        bin_info = self.dws_bin.detect()
        dt_cfg = self._get_dingtalk_config()
        active_profile = str(dt_cfg.get("active_profile") or "").strip()
        if not bin_info["installed"] or not active_profile:
            raise ValueError("尚未登录或选定钉钉组织账号，请先扫码连接钉钉")
        with self._lock:
            cdata = self._load_console_data()
        dt_vaults = [
            v
            for v in (cdata.get("vaults") or [])
            if isinstance(v, dict) and v.get("source_type") in DINGTALK_SYNC_SOURCE_TYPES
        ]
        if not dt_vaults:
            return {
                "ok": True,
                "already_running": False,
                "vault_count": 0,
                "status": self.get_dingtalk_status(),
            }
        with self._job_lock:
            if self._dt_sched_running:
                return {
                    "ok": True,
                    "already_running": True,
                    "vault_count": len(dt_vaults),
                    "status": self.get_dingtalk_status(),
                }
            self._dt_sched_manual_sweep = True
            self._dt_sched_manual_force = bool(force)
        if self._dt_sched_thread is None or not self._dt_sched_thread.is_alive():
            self._start_dingtalk_scheduler()
        self._wake_dingtalk_scheduler()
        return {
            "ok": True,
            "already_running": False,
            "vault_count": len(dt_vaults),
            "status": self.get_dingtalk_status(),
        }

    def run_dingtalk_scheduled_sweep(
        self,
        *,
        force_all: bool = False,
        force_rebuild: bool = False,
        now_ts: float | None = None,
        inter_vault_delay_sec: float = 2.0,
        poll_interval_sec: float = 0.25,
    ) -> dict[str, Any]:
        with self._job_lock:
            if self._closed or self._dt_sched_running:
                return {"ran": False, "reason": "busy_or_closed"}
            self._dt_sched_running = True
        try:
            with self._lock:
                cdata = self._load_console_data()
            dt_cfg = dict(cdata.get("dingtalk") or {}) if isinstance(cdata.get("dingtalk"), dict) else {}
            interval = normalize_dingtalk_sync_interval(
                dt_cfg.get("auto_sync_interval"),
                default=DEFAULT_DINGTALK_AUTO_SYNC_INTERVAL,
            )
            if not force_all and interval == "off":
                return {"ran": False, "reason": "disabled"}
            if not force_all and bool(dt_cfg.get("auto_sync_auth_required")):
                return {"ran": False, "reason": "auth_required"}

            bin_info = self.dws_bin.detect()
            active_profile = str(dt_cfg.get("active_profile") or "").strip()
            if not bin_info["installed"] or not active_profile:
                return {"ran": False, "reason": "not_authenticated"}

            vaults = [v for v in (cdata.get("vaults") or []) if isinstance(v, dict)]
            if force_all:
                targets = [
                    v for v in vaults if str(v.get("source_type") or "") in DINGTALK_SYNC_SOURCE_TYPES
                ]
            else:
                with self._job_lock:
                    backoff_snap = dict(self._dt_sched_backoff_until)
                targets, _ = compute_due_dingtalk_vaults(
                    vaults,
                    interval=interval,
                    now_ts=now_ts,
                    backoff_until_map=backoff_snap,
                    schedule_anchor_ts=_parse_iso_timestamp(dt_cfg.get("auto_sync_schedule_updated_at")),
                )
            if not targets:
                return {"ran": False, "reason": "none_due"}

            synced_count = 0
            partial_count = 0
            failed_count = 0
            skipped_count = 0
            auth_tripped = False
            last_error = ""
            interval_sec = DINGTALK_AUTO_SYNC_INTERVALS.get(interval, 86400)

            def _apply_backoff_after_finish(vid_b: str, *, finish_ts: float, partial_saved: bool = False) -> None:
                with self._job_lock:
                    streak = self._dt_sched_fail_streak.get(vid_b, 0) + 1
                    self._dt_sched_fail_streak[vid_b] = streak
                    if partial_saved:
                        base_delay = max(float(interval_sec), min(900.0 * (2 ** (streak - 1)), 21600.0))
                    else:
                        base_delay = min(300.0 * (2 ** (streak - 1)), 21600.0)
                    jitter = random.uniform(0.85, 1.15)
                    self._dt_sched_backoff_until[vid_b] = finish_ts + base_delay * jitter

            for idx, rec in enumerate(targets):
                if self._dt_sched_stop.is_set():
                    break
                if not force_all:
                    live_cfg = self._get_dingtalk_config()
                    if normalize_dingtalk_sync_interval(live_cfg.get("auto_sync_interval")) == "off":
                        break
                vid = str(rec.get("id") or "").strip()
                vname = str(rec.get("name") or vid)
                if not vid:
                    skipped_count += 1
                    continue
                with self._job_lock:
                    if self._closed:
                        break
                    if vid in self._active_sync_jobs or vid in self._active_compile_jobs:
                        skipped_count += 1
                        continue
                try:
                    job = self.start_sync_job(vid, force=force_rebuild, trigger="scheduler")
                except ConflictError as exc:
                    if exc.code in {"REDACTION_IN_PROGRESS", "REDACTION_FAILED"}:
                        skipped_count += 1
                        continue
                    failed_count += 1
                    last_error = f"{vname}: {str(exc)[:200]}"
                    _apply_backoff_after_finish(vid, finish_ts=time.time())
                    continue
                except Exception as exc:
                    failed_count += 1
                    err_msg = str(exc)
                    last_error = f"{vname}: {err_msg[:200]}"
                    _apply_backoff_after_finish(vid, finish_ts=time.time())
                    err_cat = exc.category if isinstance(exc, DwsError) else str(getattr(exc, "category", "") or "")
                    if err_cat == "auth":
                        auth_tripped = True
                        break
                    continue

                jid = str(job.get("job_id") or "")
                deadline = time.monotonic() + 1800.0
                final_job = job
                while jid and time.monotonic() < deadline:
                    with self._job_lock:
                        cur_job = self._jobs.get(jid)
                        if cur_job is not None:
                            final_job = dict(cur_job)
                    if final_job.get("status") != "running":
                        break
                    if self._dt_sched_stop.wait(poll_interval_sec):
                        break

                finish_now = time.time()
                st_val = str(final_job.get("status") or "")
                dt_st_val = str(final_job.get("dingtalk_status") or "").upper()
                err_cat = str(final_job.get("error_category") or "")
                if st_val == "done":
                    synced_count += 1
                    with self._job_lock:
                        self._dt_sched_backoff_until.pop(vid, None)
                        self._dt_sched_fail_streak.pop(vid, None)
                elif st_val == "running":
                    skipped_count += 1
                    with self._job_lock:
                        self._dt_sched_backoff_until[vid] = finish_now + 300.0
                elif st_val == "partial":
                    partial_count += 1
                    err_msg = str(final_job.get("error") or f"部分同步 ({dt_st_val or 'partial'})")
                    last_error = f"{vname}: {err_msg[:200]}"
                    _apply_backoff_after_finish(
                        vid,
                        finish_ts=finish_now,
                        partial_saved=(dt_st_val == "PARTIAL_SAVED"),
                    )
                    if err_cat == "auth":
                        auth_tripped = True
                        break
                elif st_val in {"failed", "error"}:
                    failed_count += 1
                    err_msg = str(final_job.get("error") or "同步失败")
                    last_error = f"{vname}: {err_msg[:200]}"
                    _apply_backoff_after_finish(vid, finish_ts=finish_now)
                    if err_cat == "auth":
                        auth_tripped = True
                        break
                else:
                    skipped_count += 1

                if idx < len(targets) - 1 and inter_vault_delay_sec > 0 and not self._dt_sched_stop.is_set():
                    self._dt_sched_stop.wait(inter_vault_delay_sec)

            updates: dict[str, Any] = {"auto_sync_last_run_at": _now_iso()}
            if auth_tripped:
                updates["auto_sync_auth_required"] = True
            elif failed_count == 0 and partial_count == 0 and synced_count > 0:
                updates["auto_sync_last_error"] = ""
                updates["auto_sync_auth_required"] = False
            if last_error:
                updates["auto_sync_last_error"] = last_error
            self._update_dingtalk_config(updates)
            return {
                "ran": True,
                "synced": synced_count,
                "partial": partial_count,
                "failed": failed_count,
                "skipped": skipped_count,
                "auth_required": auth_tripped,
                "error": last_error,
            }
        finally:
            with self._job_lock:
                self._dt_sched_running = False

    def _dingtalk_scheduler_loop(self) -> None:
        if self._dt_sched_startup_delay_sec > 0:
            self._dt_sched_wake.wait(self._dt_sched_startup_delay_sec)
        while not self._dt_sched_stop.is_set():
            with self._job_lock:
                force_all = self._dt_sched_manual_sweep
                force_rebuild = self._dt_sched_manual_force
                self._dt_sched_manual_sweep = False
                self._dt_sched_manual_force = False
                self._dt_sched_wake.clear()
            try:
                self.run_dingtalk_scheduled_sweep(force_all=force_all, force_rebuild=force_rebuild)
            except Exception as exc:
                try:
                    self._update_dingtalk_config({"auto_sync_last_error": str(exc)[:200]})
                except Exception:
                    pass
            if self._dt_sched_stop.is_set():
                break
            self._dt_sched_wake.wait(self._dt_sched_tick_sec)

    def _update_dingtalk_vault_sync_ts(self, vault_id: str, synced_at: str) -> None:
        self._update_dingtalk_vault_sync_meta(vault_id, synced_at=synced_at, dt_status="SUCCEEDED")

    def _update_dingtalk_vault_sync_meta(
        self,
        vault_id: str,
        *,
        synced_at: str = "",
        dt_status: str = "",
        dm_skipped_count: int | None = None,
        fetch_mode: str = "",
    ) -> None:
        eff_st = str(dt_status or "").upper()
        if not synced_at and dm_skipped_count is None and not fetch_mode:
            return

        def _mut(tx: _StateTx) -> None:
            changed = False
            for v in tx.console.get("vaults") or []:
                if isinstance(v, dict) and str(v.get("id") or "") == vault_id:
                    if synced_at and eff_st == "SUCCEEDED":
                        v["dingtalk_last_synced_at"] = synced_at
                        changed = True
                    elif synced_at and eff_st == "PARTIAL_SAVED":
                        v["dingtalk_last_partial_at"] = synced_at
                        changed = True
                    if dm_skipped_count is not None:
                        v["dingtalk_dm_skipped_count"] = max(0, int(dm_skipped_count))
                        changed = True
                    if fetch_mode:
                        v["dingtalk_fetch_mode"] = str(fetch_mode)
                        changed = True
                    break
            if not changed:
                tx.save_console = False

        self._mutate_state(_mut)

    def _list_dingtalk_profiles_safe(self) -> list[dict[str, Any]]:
        bin_info = self.dws_bin.detect()
        if not bin_info["installed"]:
            return []
        try:
            payload = self.dws_runner.run_json("profile", "list", [], timeout_sec=15)
            return _parse_profiles_payload(payload)
        except Exception:
            return []

    def get_dingtalk_status(self, *, is_remote_client: bool = False) -> dict[str, Any]:
        bin_info = self.dws_bin.detect()
        auth_state = read_auth_state(self.dws_bin.dws_cfg_dir)
        disk_epoch = int(auth_state.get("auth_epoch") or 0)
        disk_state = str(auth_state.get("state") or "ACTIVE")
        disk_revoked = {str(p).strip() for p in (auth_state.get("revoked_profiles") or []) if str(p).strip()}
        dt_cfg = self._get_dingtalk_config()
        active_profile = str(dt_cfg.get("active_profile") or "").strip()
        if disk_state == "LOGGED_OUT" or (active_profile and active_profile in disk_revoked):
            active_profile = ""
        profiles = self._list_dingtalk_profiles_safe() if bin_info["installed"] else []
        authenticated = False
        if bin_info["installed"] and profiles and disk_state != "LOGGED_OUT":
            if active_profile and any(
                p.get("profile") == active_profile and bool(p.get("token_valid", True))
                for p in profiles
            ):
                authenticated = True
            elif len(profiles) == 1:
                only = profiles[0]
                only_prof = str(only.get("profile") or "").strip()
                only_valid = bool(only.get("token_valid", True)) and only_prof not in disk_revoked
                if only_prof and only_valid and disk_state in {"ACTIVE", "LOGOUT_PARTIAL"}:
                    applied, new_cfg = self._update_dingtalk_config_if_epoch(
                        {
                            "active_profile": only_prof,
                            "corp_id": str(only.get("corp_id") or ""),
                            "corp_name": str(only.get("corp_name") or ""),
                            "user_name": str(only.get("user_name") or ""),
                            "region": str(only.get("region") or "cn"),
                            "installed_bin_path": str(bin_info.get("bin_path") or ""),
                            "auto_sync_auth_required": False,
                        },
                        expected_auth_epoch=disk_epoch,
                    )
                    if applied:
                        active_profile = only_prof
                        authenticated = True
                        dt_cfg = new_cfg
            else:
                authenticated = any(
                    bool(p.get("token_valid", True)) and str(p.get("profile") or "").strip() not in disk_revoked
                    for p in profiles
                )

        matched_active = next((p for p in profiles if p.get("profile") == active_profile), None) if active_profile else None
        active_corp_name = str(
            (dt_cfg.get("corp_name") if active_profile else "")
            or (matched_active.get("corp_name") if matched_active else "")
            or ""
        )
        active_user_name = str(
            (dt_cfg.get("user_name") if active_profile else "")
            or (matched_active.get("user_name") if matched_active else "")
            or ""
        )

        with self._lock:
            cdata = self._load_console_data()
        all_vaults = [v for v in (cdata.get("vaults") or []) if isinstance(v, dict)]
        connected_vaults: list[dict[str, Any]] = []
        for v in all_vaults:
            if v.get("source_type") not in DINGTALK_SYNC_SOURCE_TYPES:
                continue
            vid = str(v.get("id") or "")
            v_sens = bool(v.get("sensitive", False))
            v_egress = str(v.get("llm_egress") or "")
            v_rstate = str(v.get("redaction_state") or "idle")
            v_fm = str(v.get("dingtalk_fetch_mode") or "")
            raw_p = str(v.get("path") or "").strip()
            if raw_p:
                try:
                    vp = Path(raw_p).expanduser().resolve()
                    vcfg = VaultConfig.load(vp)
                    v_sens = is_private_vault(vcfg, vault_id=vid, config_dir=self.config_dir)
                    v_egress = str(vcfg.llm_egress or "")
                    v_rstate = str(vcfg.redaction_state or "idle")
                    if not v_fm and v.get("source_type") == "dingtalk_chat":
                        v_fm = _read_wal_fetch_mode_ro(vp)
                except Exception:
                    pass
            conn_entry: dict[str, Any] = {
                "vault_id": vid,
                "name": str(v.get("name") or ""),
                "source_type": str(v.get("source_type") or ""),
                "target_id": str(v.get("dingtalk_target_id") or ""),
                "last_synced_at": str(v.get("dingtalk_last_synced_at") or ""),
                "last_partial_at": str(v.get("dingtalk_last_partial_at") or ""),
                "redaction_state": v_rstate,
                "sensitive": v_sens,
                "llm_egress": v_egress,
            }
            if v.get("dingtalk_dm_skipped_count") is not None:
                conn_entry["dm_skipped_count"] = int(v.get("dingtalk_dm_skipped_count") or 0)
            if v_fm:
                conn_entry["fetch_mode"] = v_fm
            if v.get("source_type") == "dingtalk_chat":
                raw_filt = v.get("dingtalk_filter") if isinstance(v.get("dingtalk_filter"), dict) else {}
                conn_entry["lookback_days"] = _normalize_chat_lookback_days(raw_filt.get("days"), default=7)
            connected_vaults.append(conn_entry)
        sched_interval = normalize_dingtalk_sync_interval(
            dt_cfg.get("auto_sync_interval"),
            default=DEFAULT_DINGTALK_AUTO_SYNC_INTERVAL,
        )
        with self._job_lock:
            sched_running = bool(self._dt_sched_running)
            backoff_snap = dict(self._dt_sched_backoff_until)
        _, next_run_ts = compute_due_dingtalk_vaults(
            all_vaults,
            interval=sched_interval,
            backoff_until_map=backoff_snap,
            schedule_anchor_ts=_parse_iso_timestamp(dt_cfg.get("auto_sync_schedule_updated_at")),
        )
        next_run_iso = _format_epoch_iso_shanghai(next_run_ts) if next_run_ts is not None else ""
        return {
            "bin_installed": bool(bin_info["installed"]),
            "bin_version": str(bin_info["version"] or ""),
            "bin_path": str(bin_info["bin_path"] or ""),
            "authenticated": authenticated,
            "profiles": profiles,
            "active_profile": active_profile,
            "active_corp_name": active_corp_name,
            "active_user_name": active_user_name,
            "needs_profile_pick": compute_needs_profile_pick(profiles, active_profile),
            "connected_vaults": connected_vaults,
            "is_remote_client": bool(is_remote_client),
            "login_state": self.dingtalk_login.current_state(),
            "auto_sync_interval": sched_interval,
            "auto_sync_interval_sec": DINGTALK_AUTO_SYNC_INTERVALS[sched_interval],
            "auto_sync_last_run_at": str(dt_cfg.get("auto_sync_last_run_at") or ""),
            "auto_sync_next_run_at": next_run_iso,
            "auto_sync_running": sched_running,
            "auto_sync_last_error": str(dt_cfg.get("auto_sync_last_error") or ""),
            "auth_required": bool(dt_cfg.get("auto_sync_auth_required", False)),
            "auth_epoch": disk_epoch,
            "auth_state": disk_state,
        }

    def install_dingtalk_cli(self, *, force: bool = False) -> dict[str, Any]:
        res = self.dws_bin.install_managed(force=force)
        if res.get("bin_path"):
            self._update_dingtalk_config({"installed_bin_path": str(res["bin_path"])})
        return res

    def start_dingtalk_login(
        self,
        *,
        mode: str = "device",
        intl: bool = False,
        lang: str = "zh",
        remote_client: bool = False,
    ) -> dict[str, Any]:
        dt_cfg = self._get_dingtalk_config()
        return self.dingtalk_login.start_login(
            mode=mode,
            intl=intl,
            lang=lang,
            remote_client=remote_client,
            active_profile_hint=str(dt_cfg.get("active_profile") or ""),
        )

    def get_dingtalk_login_status(self, session_id: str) -> dict[str, Any]:
        st = self.dingtalk_login.get_status(session_id)
        if (
            st.get("state") in {"AUTHENTICATED", "PAT_PENDING"}
            and st.get("profiles")
            and not st.get("needs_profile_pick")
            and "auth_epoch" in st
        ):
            profiles = st["profiles"]
            dt_cfg = self._get_dingtalk_config()
            active = str(dt_cfg.get("active_profile") or "")
            picked = next((p for p in profiles if p.get("profile") == active and bool(p.get("token_valid", True))), None)
            if picked is None and len(profiles) == 1 and bool(profiles[0].get("token_valid", True)):
                picked = profiles[0]
            if picked is None:
                org_curs = [p for p in profiles if p.get("is_org_current") and bool(p.get("token_valid", True))]
                if len(org_curs) == 1:
                    picked = org_curs[0]
            if picked is not None:
                self._update_dingtalk_config_if_epoch(
                    {
                        "active_profile": str(picked.get("profile") or ""),
                        "corp_id": str(picked.get("corp_id") or ""),
                        "corp_name": str(picked.get("corp_name") or ""),
                        "user_name": str(picked.get("user_name") or ""),
                        "region": str(picked.get("region") or "cn"),
                        "auto_sync_auth_required": False,
                    },
                    expected_auth_epoch=int(st["auth_epoch"]),
                )
        return st

    def cancel_dingtalk_login(self, session_id: str) -> dict[str, Any]:
        return self.dingtalk_login.cancel_login(session_id)

    def set_dingtalk_profile(self, profile: str) -> dict[str, Any]:
        sel = str(profile or "").strip()
        if not sel:
            raise ValueError("请指定要切换的钉钉组织账号")
        auth_snap = read_auth_state(self.dws_bin.dws_cfg_dir)
        disk_epoch = int(auth_snap.get("auth_epoch") or 0)
        disk_state = str(auth_snap.get("state") or "ACTIVE")
        disk_revoked = {str(p).strip() for p in (auth_snap.get("revoked_profiles") or []) if str(p).strip()}
        if disk_state not in {"ACTIVE", "LOGOUT_PARTIAL"} or sel in disk_revoked:
            raise ConflictError("当前登录态不允许切换到该账号，请重新扫码登录", code="AUTH_EPOCH_CHANGED")
        profiles = self._list_dingtalk_profiles_safe()
        matched = next((p for p in profiles if p.get("profile") == sel), None)
        if matched is None:
            raise ValueError(f"账号 '{sel}' 不在当前已登录列表中")
        applied, updated = self._update_dingtalk_config_if_epoch(
            {
                "active_profile": str(matched["profile"]),
                "corp_id": str(matched.get("corp_id") or ""),
                "corp_name": str(matched.get("corp_name") or ""),
                "user_name": str(matched.get("user_name") or ""),
                "region": str(matched.get("region") or "cn"),
                "auto_sync_auth_required": False,
            },
            expected_auth_epoch=disk_epoch,
        )
        if not applied:
            raise ConflictError("auth_epoch_changed", code="AUTH_EPOCH_CHANGED")
        return {
            "ok": True,
            "active_profile": updated["active_profile"],
            "corp_name": updated.get("corp_name", ""),
            "user_name": updated.get("user_name", ""),
            "auth_epoch": disk_epoch,
        }

    def logout_dingtalk(self, *, profile: str = "", all_accounts: bool = False) -> dict[str, Any]:
        res = self.dingtalk_login.logout(profile=profile, all_accounts=all_accounts)
        logout_epoch = int(res.get("auth_epoch") or 0)
        rem_profiles = res.get("profiles") or []
        dt_cfg = self._get_dingtalk_config()
        cur_active = str(dt_cfg.get("active_profile") or "")
        should_clear = (
            all_accounts
            or not profile
            or cur_active == profile
            or not any(p.get("profile") == cur_active and bool(p.get("token_valid", True)) for p in rem_profiles)
        )
        if should_clear:
            self._update_dingtalk_config_if_epoch(
                {"active_profile": "", "corp_id": "", "corp_name": "", "user_name": ""},
                expected_auth_epoch=logout_epoch,
                allow_logout_clear=True,
            )
        else:
            self._update_dingtalk_config_if_epoch(
                {},
                expected_auth_epoch=logout_epoch,
                allow_logout_clear=True,
            )
        return {"ok": True, "status": self.get_dingtalk_status()}

    def _require_dingtalk_profile(self) -> tuple[str, dict[str, Any]]:
        auth_snap = read_auth_state(self.dws_bin.dws_cfg_dir)
        disk_epoch = int(auth_snap.get("auth_epoch") or 0)
        disk_state = str(auth_snap.get("state") or "ACTIVE")
        disk_revoked = {str(p).strip() for p in (auth_snap.get("revoked_profiles") or []) if str(p).strip()}
        if disk_state == "LOGGED_OUT":
            raise DwsError("尚未登录或已退出钉钉组织账号", category="auth", reason="auth_required")
        dt_cfg = self._get_dingtalk_config()
        prof = str(dt_cfg.get("active_profile") or "").strip()
        if prof in disk_revoked:
            prof = ""
        if not prof and disk_state in {"ACTIVE", "LOGOUT_PARTIAL"}:
            profiles = [
                p
                for p in self._list_dingtalk_profiles_safe()
                if str(p.get("profile") or "").strip() not in disk_revoked and bool(p.get("token_valid", True))
            ]
            if len(profiles) == 1:
                cand_prof = str(profiles[0]["profile"]).strip()
                applied, new_cfg = self._update_dingtalk_config_if_epoch(
                    {
                        "active_profile": cand_prof,
                        "corp_id": str(profiles[0].get("corp_id") or ""),
                        "corp_name": str(profiles[0].get("corp_name") or ""),
                        "user_name": str(profiles[0].get("user_name") or ""),
                        "region": str(profiles[0].get("region") or "cn"),
                        "auto_sync_auth_required": False,
                    },
                    expected_auth_epoch=disk_epoch,
                )
                if applied:
                    prof = cand_prof
                    dt_cfg = new_cfg
        if not prof:
            raise DwsError("尚未登录或选定钉钉组织账号", category="auth", reason="auth_required")
        return prof, dt_cfg

    @staticmethod
    def _unwrap_dws_list(payload: Any, keys: tuple[str, ...]) -> tuple[list[dict[str, Any]], bool]:
        return _extract_dws_list_strict(payload, keys)

    def list_dingtalk_groups(self) -> dict[str, Any]:
        prof, _ = self._require_dingtalk_profile()
        return _list_dingtalk_groups_impl(self.dws_runner, profile=prof)

    @staticmethod
    def _format_dws_ts(raw: Any) -> str:
        if raw is None or raw == "":
            return ""
        if isinstance(raw, (int, float)) or (isinstance(raw, str) and raw.strip().isdigit()):
            try:
                num = float(raw)
                if num > 1e11:
                    num /= 1000.0
                from datetime import datetime, timedelta, timezone

                tz_sh = timezone(timedelta(hours=8))
                return datetime.fromtimestamp(num, tz=tz_sh).strftime("%Y-%m-%d %H:%M")
            except (ValueError, OSError, OverflowError):
                return str(raw)
        return str(raw).strip()

    def list_dingtalk_wikis(self, *, scope: str = "all") -> dict[str, Any]:
        prof, _ = self._require_dingtalk_profile()
        eff_scope = (scope or "all").strip().lower()
        types_to_query = (
            ["orgWikiSpace"]
            if eff_scope == "org"
            else (["myWikiSpace"] if eff_scope == "my" else ["orgWikiSpace", "myWikiSpace"])
        )
        spaces: list[dict[str, Any]] = []
        seen: set[str] = set()
        complete = True
        for stype in types_to_query:
            payload = self.dws_runner.run_json(
                "wiki",
                "+space-list",
                ["--type", stype, "--limit", "50", "--page-all"],
                profile=prof,
                timeout_sec=30,
            )
            raw_list, page_complete = self._unwrap_dws_list(payload, ("spaces", "wikiSpaces", "items", "workspaces"))
            if not page_complete:
                complete = False
            for item in raw_list:
                wid = str(item.get("workspaceId") or item.get("spaceId") or item.get("id") or "").strip()
                if not wid or wid in seen:
                    continue
                seen.add(wid)
                spaces.append(
                    {
                        "workspace_id": wid,
                        "name": str(item.get("name") or item.get("title") or wid).strip(),
                        "space_type": str(item.get("spaceType") or stype).strip(),
                        "description": str(item.get("description") or "").strip(),
                    }
                )
        with self._lock:
            cdata = self._load_console_data()
        connected_map = {
            str(v.get("dingtalk_target_id") or ""): str(v.get("id") or "")
            for v in (cdata.get("vaults") or [])
            if isinstance(v, dict) and v.get("source_type") == "dingtalk_wiki" and v.get("dingtalk_target_id")
        }
        return {"spaces": spaces, "complete": complete, "connected_map": connected_map}

    def preview_dingtalk_minutes(
        self,
        *,
        scope: str = "all",
        days: int = 30,
        tag_id: str = "",
    ) -> dict[str, Any]:
        prof, _ = self._require_dingtalk_profile()
        eff_scope = scope if scope in {"mine", "shared", "all"} else "all"
        if tag_id:
            payload = self.dws_runner.run_json(
                "minutes", "tag", ["query", "--tag-id", tag_id], profile=prof, timeout_sec=30
            )
        elif days and int(days) > 0:
            from datetime import datetime, timedelta, timezone

            start_dt = (datetime.now(timezone.utc) - timedelta(days=int(days))).astimezone(
                timezone(timedelta(hours=8))
            )
            payload = self.dws_runner.run_json(
                "minutes",
                "+search",
                ["--scope", eff_scope, "--start", start_dt.replace(microsecond=0).isoformat(), "--limit", "20"],
                profile=prof,
                timeout_sec=30,
            )
        else:
            payload = self.dws_runner.run_json(
                "minutes",
                f"+list-{eff_scope}",
                ["--limit", "20"],
                profile=prof,
                timeout_sec=30,
            )
        raw_items, complete = self._unwrap_dws_list(payload, ("minutes", "items", "list", "tasks"))
        tags: list[dict[str, Any]] = []
        try:
            tag_payload = self.dws_runner.run_json("minutes", "tag", ["list"], profile=prof, timeout_sec=15)
            t_raw, _ = self._unwrap_dws_list(tag_payload, ("tags", "items", "list"))
            for t in t_raw:
                if t.get("tagId") or t.get("id"):
                    tags.append(
                        {
                            "tag_id": str(t.get("tagId") or t.get("id")),
                            "name": str(t.get("name") or t.get("title") or ""),
                        }
                    )
        except Exception:
            tags = []
        samples = [
            {
                "task_uuid": str(it.get("taskUuid") or it.get("task_uuid") or it.get("id") or ""),
                "title": str(it.get("title") or it.get("name") or ""),
                "recorded_at": self._format_dws_ts(
                    it.get("startTime") or it.get("recordedAt") or it.get("createTime") or ""
                ),
                "status": str(it.get("status") or it.get("state") or "ready"),
            }
            for it in raw_items[:10]
        ]
        return {"count": len(raw_items), "complete": complete, "sample_items": samples, "tags": tags}

    def _schedule_trash_cleanup_retry(self, vault_id: str, vpath: Path, expected_epoch: int) -> None:
        """Retry clearing deferred `.trash.json` index generations until empty or closed."""
        def _worker() -> None:
            for delay in (0.5, 1.5, 3.0, 5.0):
                with self._job_lock:
                    if self._closed:
                        return
                time.sleep(delay)
                try:
                    cfg_cur = VaultConfig.load(vpath, strict=True)
                except Exception:
                    return
                if int(cfg_cur.redaction_epoch) != expected_epoch or cfg_cur.redaction_state != "pending_cleanup":
                    return
                active_gen = _read_active_generation_id(cfg_cur.index_root)
                rem = _purge_all_index_generations(cfg_cur.index_root, keep_gen=active_gen)
                if not rem:
                    self._update_vault_privacy_metadata(
                        vault_id,
                        vpath,
                        {"redaction_state": "complete"},
                        expected_epoch=expected_epoch,
                    )
                    return

        t = threading.Thread(target=_worker, name=f"wctx-trash-{vault_id}", daemon=True)
        with self._job_lock:
            self._redaction_threads[f"{vault_id}:trash:{expected_epoch}"] = t
        t.start()

    def _update_vault_privacy_metadata(
        self,
        vault_id: str,
        vpath: Path,
        fields: dict[str, Any],
        *,
        expected_epoch: int | None = None,
    ) -> bool:
        """Atomically persist privacy/redaction fields to both `vault.json` and `console.json["vaults"]`."""
        def _mut(tx: _StateTx) -> bool:
            with file_lock(vpath / ".vault.lock", blocking=True):
                cfg_path, vc_raw = _read_vault_json_strict(vpath)
                cur_epoch = int(vc_raw.get("redaction_epoch") or 0)
                if expected_epoch is not None and cur_epoch != expected_epoch:
                    tx.save_console = False
                    return False
                vc_raw.update(fields)
                _atomic_write_json(cfg_path, vc_raw)
            updated = False
            for v in tx.console.get("vaults") or []:
                if isinstance(v, dict) and str(v.get("id") or "") == vault_id:
                    v.update(fields)
                    updated = True
                    break
            if not updated:
                tx.save_console = False
            return True

        return bool(self._mutate_state(_mut))

    def _cancel_and_drain_vault_jobs(self, vault_id: str, *, timeout_sec: float = 15.0) -> None:
        deadline = time.monotonic() + max(0.5, float(timeout_sec))
        while True:
            with self._job_lock:
                active_jids = [
                    jid
                    for jid in (
                        self._active_sync_jobs.get(vault_id),
                        self._active_compile_jobs.get(vault_id),
                        self._active_digest_jobs.get(vault_id),
                    )
                    if jid
                ]
                for jid in active_jids:
                    ev = self._job_cancel_events.get(jid)
                    if ev is not None:
                        ev.set()
                    jrec = self._jobs.get(jid)
                    if isinstance(jrec, dict) and jrec.get("status") == "running":
                        prog = jrec.get("progress")
                        if isinstance(prog, dict):
                            prog["phase"] = "cancelling"
                threads = [
                    self._job_threads[jid]
                    for jid in active_jids
                    if jid in self._job_threads and self._job_threads[jid].is_alive()
                ]
            if not active_jids:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _RedactionBusyError(
                    f"知识库 '{vault_id}' 仍有未退出的同步/编译任务，请稍后重试脱敏",
                    code="REDACTION_IN_PROGRESS",
                )
            if threads:
                threads[0].join(timeout=min(0.25, remaining))
            else:
                time.sleep(min(0.05, remaining))
        rem_enr = max(0.2, deadline - time.monotonic())
        if not self._enrichment_scheduler.pause_and_drain_vault(vault_id, timeout_sec=rem_enr):
            raise _RedactionBusyError(
                f"知识库 '{vault_id}' 仍有未退出的异步视觉/OCR 任务，请稍后重试脱敏",
                code="REDACTION_IN_PROGRESS",
            )

    def _execute_redaction_barrier(
        self,
        vault_id: str,
        vpath: Path,
        *,
        expected_epoch: int,
        new_eff_egress: str,
        lock_timeout_sec: float = 10.0,
    ) -> dict[str, Any]:
        # Pre-mutation phase: busy/drain timeouts MUST keep redaction_state="pending" (never "failed").
        lock_stack = contextlib.ExitStack()
        cfg_cur: VaultConfig | None = None
        try:
            self._cancel_and_drain_vault_jobs(vault_id)
            cfg_cur = VaultConfig.load(vpath, strict=True)
            if int(cfg_cur.redaction_epoch) != expected_epoch:
                lock_stack.close()
                self._enrichment_scheduler.resume_vault(vault_id)
                return {
                    "ok": False,
                    "aborted": True,
                    "redaction_state": cfg_cur.redaction_state,
                    "redaction_epoch": int(cfg_cur.redaction_epoch),
                }
            enrich_lock_p = cfg_cur.index_root / ENRICH_LOCK_FILENAME
            sync_lock_p = cfg_cur.mirrors_root / ".sync.lock"
            try:
                lock_stack.enter_context(
                    file_lock(
                        enrich_lock_p,
                        blocking=True,
                        timeout=lock_timeout_sec,
                        busy_message=f"知识库 '{vault_id}' 异步富化锁忙，请稍后重试脱敏",
                    )
                )
            except RuntimeError as exc:
                raise _RedactionBusyError(str(exc), code="REDACTION_IN_PROGRESS") from exc
            try:
                lock_stack.enter_context(
                    file_lock(
                        sync_lock_p,
                        blocking=True,
                        timeout=lock_timeout_sec,
                        busy_message=f"知识库 '{vault_id}' 同步锁忙，请稍后重试脱敏",
                    )
                )
            except RuntimeError as exc:
                raise _RedactionBusyError(str(exc), code="REDACTION_IN_PROGRESS") from exc
        except _RedactionBusyError as exc:
            lock_stack.close()
            self._enrichment_scheduler.resume_vault(vault_id)
            return {
                "ok": False,
                "aborted": False,
                "busy": True,
                "code": "REDACTION_IN_PROGRESS",
                "redaction_state": "pending",
                "redaction_epoch": expected_epoch,
                "error": str(exc),
            }

        try:
            assert cfg_cur is not None
            # Close live gateway service handle so old SQLite index files can be removed cleanly.
            self.gateway.remove_vault(vault_id)

            # Checkpoint and close async enrichment WAL queue cleanly before redaction & mirror wipe.
            EnrichmentQueue.checkpoint_and_close(cfg_cur.mirrors_root)

            red_rep = redact_vault_dingtalk_files(vpath, expected_redaction_epoch=expected_epoch)
            if red_rep.get("aborted"):
                cfg_chk = VaultConfig.load(vpath, strict=True)
                return {"ok": False, "aborted": True, "redaction_state": cfg_chk.redaction_state, "redaction_epoch": int(cfg_chk.redaction_epoch)}
            if not red_rep.get("ok"):
                raise RuntimeError(f"脱敏失败：{red_rep.get('reason') or 'unknown'}")

            # Physically quarantine pre-redaction wiki/ + wiki/digests/ before rebuilding the index.
            quarantined = _quarantine_wiki_dir(vpath, cfg_cur.wiki_root, expected_epoch)

            # Clear pre-redaction mirrors and mirrors/.previous/ while preserving .sync.lock inode.
            _clear_mirrors_for_redaction(
                cfg_cur.mirrors_root,
                preserve_dir=cfg_cur.index_root,
                preserve_names=frozenset({".sync.lock"}),
            )
            EnrichmentQueue.remove_queue_files(cfg_cur.mirrors_root)

            # Purge ALL old index generations (bypassing KEEP_GENERATIONS=2) and track undeletable dirs in .trash.json.
            _purge_all_index_generations(cfg_cur.index_root, keep_gen="")

            cfg_chk = VaultConfig.load(vpath, strict=True)
            if int(cfg_chk.redaction_epoch) != expected_epoch:
                return {"ok": False, "aborted": True, "redaction_state": cfg_chk.redaction_state, "redaction_epoch": int(cfg_chk.redaction_epoch)}

            # Rebuild clean mirrors and a fresh FTS5 generation strictly from redacted sources while holding both locks.
            _sync_vault_locked(
                cfg_chk,
                vault_id=vault_id,
                force=True,
                config_dir=self.config_dir,
                rebuild=True,
                enrich_mode="none",
            )

            # Defensively drop mirrors/.previous/ if recreated and purge any older generations != active.
            prev_dir = cfg_cur.mirrors_root / ".previous"
            if prev_dir.is_dir() and not prev_dir.is_symlink():
                shutil.rmtree(prev_dir, ignore_errors=True)
            active_gen = _read_active_generation_id(cfg_cur.index_root)
            deferred_trash = _purge_all_index_generations(cfg_cur.index_root, keep_gen=active_gen)
            if not deferred_trash:
                deferred_trash = _read_trash_list(cfg_cur.index_root)

            final_state = "pending_cleanup" if deferred_trash else "complete"
            applied = self._update_vault_privacy_metadata(
                vault_id,
                vpath,
                {
                    "redaction_state": final_state,
                    "last_compiled_redaction_epoch": expected_epoch,
                },
                expected_epoch=expected_epoch,
            )
            if not applied:
                cfg_chk2 = VaultConfig.load(vpath, strict=True)
                return {"ok": False, "aborted": True, "redaction_state": cfg_chk2.redaction_state, "redaction_epoch": int(cfg_chk2.redaction_epoch)}

            if (cfg_cur.index_root / "current.json").is_file() or (cfg_cur.index_root / "bm25.sqlite").is_file():
                self.gateway.upsert_vault(vault_id, vpath)
            self._compile_plan_cache.pop(vault_id, None)
            self._unsynced_cache.pop(vault_id, None)

            if final_state == "pending_cleanup":
                self._schedule_trash_cleanup_retry(vault_id, vpath, expected_epoch)
            elif new_eff_egress == "only_local":
                rt_cmp = self._resolve_llm_runtime()
                if rt_cmp.get("ready") and is_local_llm_url(str(rt_cmp.get("base_url") or "")):
                    try:
                        self.start_compile_job(vault_id, trigger="redaction")
                    except Exception:
                        pass

            return {
                "ok": True,
                "aborted": False,
                "redaction_state": final_state,
                "redaction_epoch": expected_epoch,
                "quarantined": quarantined,
                "redaction": red_rep,
                "pending_cleanup": deferred_trash,
            }
        except Exception as exc:
            try:
                self._update_vault_privacy_metadata(
                    vault_id,
                    vpath,
                    {"redaction_state": "failed"},
                    expected_epoch=expected_epoch,
                )
            except Exception:
                pass
            return {
                "ok": False,
                "aborted": False,
                "redaction_state": "failed",
                "redaction_epoch": expected_epoch,
                "error": str(exc),
            }
        finally:
            lock_stack.close()
            self._enrichment_scheduler.resume_vault(vault_id)

    def set_dingtalk_vault_privacy(
        self,
        vault_id: str,
        *,
        sensitive: bool | None = None,
        llm_egress: str | None = None,
        async_redaction: bool = False,
    ) -> dict[str, Any]:
        """Atomically update vault privacy flags and run the OFF->ON redaction barrier on tighten."""
        vid = str(vault_id or "").strip()
        if not vid:
            raise ValueError("缺少 vault_id")
        if sensitive is not None and not isinstance(sensitive, bool):
            raise ValueError("sensitive 必须为布尔值")
        norm_egress: str | None = None
        if llm_egress is not None:
            if not isinstance(llm_egress, str):
                raise ValueError("llm_egress 必须为字符串")
            norm_egress = llm_egress.strip().lower()
            if norm_egress not in VALID_LLM_EGRESS:
                raise ValueError(f"不支持的 llm_egress：{norm_egress}（仅支持 allow / only_local / forbid 或空字符串）")

        rec = self.get_vault_record(vid)
        if rec.get("kind") == "remote":
            raise ValueError("远端知识库不支持切换本地脱敏隐私策略")
        vpath = self.get_vault_path(vid)

        def _prepare(tx: _StateTx) -> dict[str, Any]:
            with file_lock(vpath / ".vault.lock", blocking=True):
                cfg_path, vc_raw = _read_vault_json_strict(vpath)
                cfg_strict = VaultConfig.load(vpath, strict=True)
                prev_sens = bool(cfg_strict.sensitive)
                prev_egress = str(cfg_strict.llm_egress or "")
                prev_epoch = int(cfg_strict.redaction_epoch)
                prev_state = str(cfg_strict.redaction_state or "idle")
                new_sens = prev_sens if sensitive is None else bool(sensitive)
                new_egress = prev_egress if norm_egress is None else norm_egress
                prev_eff = resolve_vault_llm_egress(prev_egress, vault_sensitive=prev_sens)
                new_eff = resolve_vault_llm_egress(new_egress, vault_sensitive=new_sens)
                is_tighten = (
                    (not prev_sens and new_sens)
                    or (_EGRESS_PREC[new_eff] > _EGRESS_PREC[prev_eff])
                    or (prev_state == "failed" and (new_sens or new_eff in RESTRICTED_EGRESS))
                )
                if not is_tighten and prev_state == "pending":
                    raise ConflictError("脱敏隔离正在进行中，禁止降级隐私策略", code="REDACTION_IN_PROGRESS")

                if is_tighten:
                    new_epoch = prev_epoch + 1
                    new_state = "pending"
                else:
                    new_epoch = prev_epoch
                    new_state = "idle" if (prev_state == "failed" and not new_sens and new_eff == "allow") else prev_state

                updates = {
                    "sensitive": new_sens,
                    "llm_egress": new_egress,
                    "redaction_epoch": new_epoch,
                    "redaction_state": new_state,
                }
                vc_raw.update(updates)
                _atomic_write_json(cfg_path, vc_raw)

            updated_console = False
            for v in tx.console.get("vaults") or []:
                if isinstance(v, dict) and str(v.get("id") or "") == vid:
                    v.update(updates)
                    updated_console = True
                    break
            if not updated_console:
                tx.save_console = False
            return {
                "is_tighten": is_tighten,
                "sensitive": new_sens,
                "llm_egress": new_egress,
                "new_eff_egress": new_eff,
                "redaction_epoch": new_epoch,
                "redaction_state": new_state,
            }

        prep = self._mutate_state(_prepare)
        # Immediately enforce fail-closed Gateway/LLM via policy key refresh.
        if (vpath / ".index" / "current.json").is_file() or (vpath / ".index" / "bm25.sqlite").is_file():
            try:
                self.gateway.upsert_vault(vid, vpath)
            except Exception:
                pass
        elif vid in self.gateway.services:
            try:
                self.gateway.upsert_vault(vid, vpath)
            except Exception:
                pass

        if not prep["is_tighten"]:
            return {
                "ok": True,
                "vault_id": vid,
                "sensitive": prep["sensitive"],
                "llm_egress": prep["llm_egress"],
                "redaction_epoch": prep["redaction_epoch"],
                "redaction_state": prep["redaction_state"],
                "barrier_ran": False,
            }

        if async_redaction:
            t = threading.Thread(
                target=self._execute_redaction_barrier,
                args=(vid, vpath),
                kwargs={
                    "expected_epoch": int(prep["redaction_epoch"]),
                    "new_eff_egress": str(prep["new_eff_egress"]),
                },
                name=f"wctx-redact-{vid}",
                daemon=True,
            )
            with self._job_lock:
                self._redaction_threads[f"{vid}:e{prep['redaction_epoch']}"] = t
            t.start()
            return {
                "ok": True,
                "vault_id": vid,
                "sensitive": prep["sensitive"],
                "llm_egress": prep["llm_egress"],
                "redaction_epoch": prep["redaction_epoch"],
                "redaction_state": "pending",
                "barrier_ran": True,
                "async": True,
            }

        barrier = self._execute_redaction_barrier(
            vid,
            vpath,
            expected_epoch=int(prep["redaction_epoch"]),
            new_eff_egress=str(prep["new_eff_egress"]),
        )
        return {
            "ok": bool(barrier.get("ok")),
            "vault_id": vid,
            "sensitive": prep["sensitive"],
            "llm_egress": prep["llm_egress"],
            "redaction_epoch": int(barrier.get("redaction_epoch") or prep["redaction_epoch"]),
            "redaction_state": str(barrier.get("redaction_state") or "failed"),
            "barrier_ran": True,
            **{k: v for k, v in barrier.items() if k in ("quarantined", "redaction", "pending_cleanup", "error", "aborted")},
        }

    def connect_dingtalk_source(
        self,
        *,
        source_type: str,
        target_id: str,
        name: str = "",
        dt_filter: dict[str, Any] | None = None,
        sync_now: bool = True,
        async_sync: bool = True,
        sensitive: bool | None = None,
        llm_egress: str | None = None,
    ) -> dict[str, Any]:
        stype = str(source_type or "").strip()
        if stype not in DINGTALK_SYNC_SOURCE_TYPES:
            raise ValueError("不支持的钉钉同步源类型")
        if sensitive is not None and not isinstance(sensitive, bool):
            raise ValueError("sensitive 必须为布尔值")
        norm_egress: str | None = None
        if llm_egress is not None:
            if not isinstance(llm_egress, str):
                raise ValueError("llm_egress 必须为字符串")
            norm_egress = llm_egress.strip().lower()
            if norm_egress not in VALID_LLM_EGRESS:
                raise ValueError(f"不支持的 llm_egress：{norm_egress}（仅支持 allow / only_local / forbid 或空字符串）")

        prof, dt_cfg = self._require_dingtalk_profile()
        eff_filter = dict(dt_filter or {})
        tid = str(target_id or "").strip()
        if stype == "dingtalk_wiki" and not tid:
            raise ValueError("请选择要同步的钉钉知识库空间")
        if stype == "dingtalk_minutes" and not tid:
            scope = str(eff_filter.get("scope") or "all")
            days = int(eff_filter.get("days") if eff_filter.get("days") is not None else 90)
            tag_id = str(eff_filter.get("tag_id") or "")
            tid = f"{scope}:{tag_id or f'days-{days}'}"
        if stype == "dingtalk_chat":
            chat_mode, sorted_cids, canon_tid = _normalize_chat_scope_filter(eff_filter)
            chat_days = _normalize_chat_lookback_days(eff_filter.get("days"), default=7)
            eff_filter = {"chat_scope_mode": chat_mode, "conversation_ids": sorted_cids, "days": chat_days}
            tid = canon_tid

        if stype == "dingtalk_wiki":
            default_label = f"钉钉知识库-{tid[:8]}"
        elif stype == "dingtalk_minutes":
            default_label = f"钉钉听记-{dt_cfg.get('corp_name') or '全部'}"
        else:
            default_label = f"钉钉群聊-{dt_cfg.get('corp_name') or '全部'}"
        display_name = str(name or "").strip() or default_label
        rt_asst = self._resolve_assistant_llm_runtime()
        cur_base = str(rt_asst.get("base_url") or "").strip().rstrip("/")
        cur_model = str(rt_asst.get("model") or "").strip()

        def _classify_privacy_delta(prev_sens: bool, prev_egress: str) -> tuple[str, bool, str]:
            req_sens = prev_sens if sensitive is None else bool(sensitive)
            req_egress = prev_egress if norm_egress is None else norm_egress
            prev_eff = resolve_vault_llm_egress(prev_egress, vault_sensitive=prev_sens)
            req_eff = resolve_vault_llm_egress(req_egress, vault_sensitive=req_sens)
            if (prev_sens and not req_sens) or (_EGRESS_PREC[req_eff] < _EGRESS_PREC[prev_eff]):
                raise ConflictError(
                    "降低已有知识库隐私级别必须通过 POST /api/integrations/dingtalk/privacy 显式切换",
                    code="PRIVACY_CHANGE_REQUIRES_TOGGLE",
                )
            if (not prev_sens and req_sens) or (_EGRESS_PREC[req_eff] > _EGRESS_PREC[prev_eff]):
                return "tighten", req_sens, req_egress
            return "same", prev_sens, prev_egress

        def _mut_register(tx: _StateTx) -> tuple[str, Path, bool, str, bool, str, str]:
            vaults = list(tx.console.get("vaults") or [])
            for existing in vaults:
                if (
                    isinstance(existing, dict)
                    and existing.get("source_type") == stype
                    and str(existing.get("dingtalk_target_id") or "") == tid
                    and str(existing.get("dingtalk_profile") or "") == prof
                ):
                    ev_vid = str(existing["id"])
                    ev_dir = Path(str(existing["path"])).expanduser().resolve()
                    # Fail-closed read from disk vault.json (never overwrite with False).
                    ev_cfg = VaultConfig.load(ev_dir, strict=True)
                    action, req_sens, req_egress = _classify_privacy_delta(
                        bool(ev_cfg.sensitive),
                        str(ev_cfg.llm_egress or ""),
                    )
                    tx.save_console = False
                    return ev_vid, ev_dir, False, action, req_sens, req_egress, str(ev_cfg.redaction_state or "idle")

            existing_ids = {str(v.get("id") or "") for v in vaults if isinstance(v, dict)}
            reused_vid = ""
            reused_dir: Path | None = None
            disk_taken: set[str] = set()
            if self.vaults_dir.is_dir():
                for cand in sorted(self.vaults_dir.iterdir(), key=lambda p: p.name):
                    if not cand.is_dir():
                        continue
                    try:
                        if not any(cand.iterdir()):
                            continue
                    except OSError:
                        continue
                    disk_taken.add(cand.name)
                    if cand.name in existing_ids:
                        continue
                    if not (cand / "vault.json").is_file():
                        continue
                    if stype == "dingtalk_chat":
                        if _read_wal_has_scope_ro(cand, tid):
                            reused_vid = cand.name
                            reused_dir = cand.resolve()
                            break
                        continue
                    st_file = cand / DINGTALK_SYNC_STATE_FILENAME
                    if not st_file.is_file():
                        continue
                    try:
                        st_raw = json.loads(st_file.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    if (
                        isinstance(st_raw, dict)
                        and str(st_raw.get("source_type") or "") == stype
                        and str(st_raw.get("target_id") or "") == tid
                        and str(st_raw.get("profile") or "") == prof
                    ):
                        reused_vid = cand.name
                        reused_dir = cand.resolve()
                        break

            if reused_vid and reused_dir is not None:
                # Fail-closed read from disk vault.json; never overwrite flags inline.
                r_cfg = VaultConfig.load(reused_dir, strict=True)
                prev_sens = bool(r_cfg.sensitive)
                prev_egress = str(r_cfg.llm_egress or "")
                action, req_sens, req_egress = _classify_privacy_delta(prev_sens, prev_egress)
                new_vid = reused_vid
                vdir = reused_dir
                vaults.append(
                    {
                        "id": new_vid,
                        "kind": "local",
                        "source_type": stype,
                        "sensitive": prev_sens,
                        "llm_egress": prev_egress,
                        "redaction_epoch": int(r_cfg.redaction_epoch),
                        "redaction_state": str(r_cfg.redaction_state or "idle"),
                        "dingtalk_profile": prof,
                        "dingtalk_target_id": tid,
                        "dingtalk_filter": eff_filter,
                        "dingtalk_last_synced_at": "",
                        "storage_mode": "managed",
                        "name": display_name,
                        "layout": "zh",
                        "path": str(vdir),
                        "added_at": _resolve_vault_created_at({}, vdir) or _now_iso(),
                    }
                )
                tx.console["vaults"] = vaults
                if action != "tighten":
                    # Refresh display name only; never overwrite existing privacy flags inline.
                    vcfg_path, vc_raw = _read_vault_json_strict(vdir)
                    if str(vc_raw.get("name") or "") != display_name:
                        vc_raw["name"] = display_name
                        _atomic_write_json(vcfg_path, vc_raw)
                    eff_v_egress = resolve_vault_llm_egress(prev_egress, vault_sensitive=prev_sens)
                    if eff_v_egress != "forbid" and (
                        eff_v_egress != "only_local" or bool(cur_base and is_local_llm_url(cur_base))
                    ):
                        _enable_vault_in_tx(tx, new_vid, base_url=cur_base, model=cur_model)
                return new_vid, vdir, True, action, req_sens, req_egress, str(r_cfg.redaction_state or "idle")

            prefix = "dt-wiki" if stype == "dingtalk_wiki" else ("dt-min" if stype == "dingtalk_minutes" else "dt-chat")
            new_vid = _slugify_vault_id(f"{prefix}-{display_name}", existing_ids | disk_taken)
            vdir = (self.vaults_dir / new_vid).resolve()
            vdir.mkdir(parents=True, exist_ok=True)
            init_vault(vdir, layout="zh", name=display_name)
            is_sens = bool(sensitive) if sensitive is not None else False
            eff_egress = norm_egress if norm_egress is not None else ""
            # Default OFF (sensitive=False, llm_egress=""); persist both fields to vault.json and console.json.
            vcfg_path = vdir / "vault.json"
            if vcfg_path.is_file():
                vc_raw = json.loads(vcfg_path.read_text(encoding="utf-8"))
                if isinstance(vc_raw, dict):
                    vc_raw["sensitive"] = is_sens
                    vc_raw["llm_egress"] = eff_egress
                    vc_raw["redaction_epoch"] = 0
                    vc_raw["redaction_state"] = "idle"
                    _atomic_write_json(vcfg_path, vc_raw)
            vaults.append(
                {
                    "id": new_vid,
                    "kind": "local",
                    "source_type": stype,
                    "sensitive": is_sens,
                    "llm_egress": eff_egress,
                    "redaction_epoch": 0,
                    "redaction_state": "idle",
                    "dingtalk_profile": prof,
                    "dingtalk_target_id": tid,
                    "dingtalk_filter": eff_filter,
                    "dingtalk_last_synced_at": "",
                    "storage_mode": "managed",
                    "name": display_name,
                    "layout": "zh",
                    "path": str(vdir),
                    "added_at": _now_iso(),
                }
            )
            tx.console["vaults"] = vaults
            eff_v_egress = resolve_vault_llm_egress(eff_egress, vault_sensitive=is_sens)
            if eff_v_egress != "forbid" and (
                eff_v_egress != "only_local" or bool(cur_base and is_local_llm_url(cur_base))
            ):
                _enable_vault_in_tx(tx, new_vid, base_url=cur_base, model=cur_model)
            return new_vid, vdir, True, "new", is_sens, eff_egress, "idle"

        vid, vpath, created, priv_action, req_sens, req_egress, r_state = self._mutate_state(_mut_register)
        cfg_check = VaultConfig.load(vpath)
        if (cfg_check.index_root / "current.json").is_file() or (cfg_check.index_root / "bm25.sqlite").is_file():
            self.gateway.upsert_vault(vid, vpath)

        if priv_action == "tighten":
            priv_res = self.set_dingtalk_vault_privacy(
                vid,
                sensitive=req_sens,
                llm_egress=req_egress,
                async_redaction=True,
            )
            return {
                "ok": True,
                "created": created,
                "vault_id": vid,
                "source_type": stype,
                "target_id": tid,
                "name": display_name,
                "path": str(vpath),
                "sensitive": req_sens,
                "llm_egress": req_egress,
                "redaction_state": "pending",
                "redaction_epoch": int(priv_res.get("redaction_epoch") or 0),
                "job": None,
            }

        job_rec: dict[str, Any] | None = None
        if sync_now and async_sync and r_state not in _PRIVACY_ACTIVE_REDACTION_STATES:
            job_rec = self.start_sync_job(vid, force=False, trigger="manual")
        return {
            "ok": True,
            "created": created,
            "vault_id": vid,
            "source_type": stype,
            "target_id": tid,
            "name": display_name,
            "path": str(vpath),
            "sensitive": bool(cfg_check.sensitive),
            "llm_egress": str(cfg_check.llm_egress or ""),
            "redaction_state": r_state,
            "redaction_epoch": int(cfg_check.redaction_epoch),
            "job": job_rec,
        }

    def disconnect_dingtalk_source(self, *, vault_id: str = "", logout: bool = False) -> dict[str, Any]:
        vid = str(vault_id or "").strip()
        removed_vault = False
        if vid:
            self.remove_vault_detailed(vid, cleanup_workspace=False)
            removed_vault = True
        if logout:
            self.logout_dingtalk(all_accounts=True)
        return {
            "ok": True,
            "removed_vault": removed_vault,
            "vault_id": vid,
            "status": self.get_dingtalk_status(),
        }

    def execute_dingtalk_live_tool(self, tool_name: str, args: dict[str, Any], cancel_token: CancelToken) -> dict[str, Any]:
        if cancel_token.is_cancelled:
            raise AssistantCancelled("请求已取消")
        prof, dt_cfg = self._require_dingtalk_profile()
        corp_label = str(dt_cfg.get("corp_name") or prof)

        if tool_name == "dt_chat_search":
            action = str(args.get("action") or "search").strip().lower()
            days = max(1, min(30, int(args.get("days") or 7)))
            limit = max(1, min(50, int(args.get("limit") or 20)))
            if action == "at_me":
                raw = self.dws_runner.run_json("chat", "+at-me", ["--days", str(days), "--limit", str(limit)], profile=prof)
            elif action == "unread":
                raw = self.dws_runner.run_json("chat", "+unread-chats", ["--count", str(limit)], profile=prof)
            elif action == "groups":
                raw = self.dws_runner.run_json("chat", "+my-groups", ["--limit", str(limit)], profile=prof)
            else:
                q_args = ["--days", str(days), "--limit", str(limit)]
                q_val = str(args.get("query") or "").strip()
                g_val = str(args.get("group") or "").strip()
                s_val = str(args.get("sender") or "").strip()
                if q_val:
                    q_args.extend(["--query", q_val])
                if g_val:
                    q_args.extend(["--group", g_val])
                if s_val:
                    q_args.extend(["--sender", s_val])
                raw = self.dws_runner.run_json("chat", "+search-msg", q_args, profile=prof)
        elif tool_name == "dt_aisearch":
            q_val = str(args.get("query") or "").strip()
            if not q_val:
                raise ValueError("dt_aisearch 缺少 query 参数")
            target = str(args.get("target") or "enterprise").strip().lower()
            if target == "person":
                raw = self.dws_runner.run_json("aisearch", "+search-person", ["--query", q_val], profile=prof)
            else:
                raw = self.dws_runner.run_json("aisearch", "enterprise", ["--queries", q_val], profile=prof)
        elif tool_name == "dt_doc_read":
            node = str(args.get("node") or "").strip()
            q_val = str(args.get("query") or "").strip()
            kw = str(args.get("keyword") or "").strip()
            if node:
                d_args = ["--node", node]
                if kw:
                    d_args.extend(["--scope", "keyword", "--keyword", kw])
                else:
                    d_args.extend(["--scope", "full"])
                raw = self.dws_runner.run_json("doc", "+fetch", d_args, profile=prof)
            elif q_val:
                raw = self.dws_runner.run_json("doc", "+search", ["--query", q_val], profile=prof)
            else:
                raise ValueError("dt_doc_read 需要提供 node 或 query")
        elif tool_name == "dt_minutes_read":
            action = str(args.get("action") or "search").strip().lower()
            tid = str(args.get("task_uuid") or "").strip()
            if action == "detail" and tid:
                raw = self.dws_runner.run_json(
                    "minutes",
                    "+detail",
                    ["--id", tid, "--artifacts", "basic,summary,keywords,todos"],
                    profile=prof,
                )
            else:
                q_val = str(args.get("query") or "").strip()
                m_args = ["--scope", "all", "--limit", "10"]
                if q_val:
                    m_args.extend(["--query", q_val])
                raw = self.dws_runner.run_json("minutes", "+search", m_args, profile=prof)
        else:
            raise DwsWriteBlockedError(f"Unknown DingTalk live tool: {tool_name}")

        items: list[dict[str, Any]] = []
        raw_list, _ = self._unwrap_dws_list(
            raw, ("items", "messages", "chats", "groups", "docs", "results", "minutes", "spaces", "list")
        )

        for row in raw_list[:10]:
            title = str(
                row.get("title")
                or row.get("groupName")
                or row.get("conversationName")
                or row.get("name")
                or row.get("senderName")
                or tool_name
            ).strip()
            ts = self._format_dws_ts(
                row.get("timestamp")
                or row.get("createTime")
                or row.get("sendTime")
                or row.get("startTime")
                or ""
            )
            snippet = str(
                row.get("content")
                or row.get("text")
                or row.get("summary")
                or row.get("snippet")
                or json.dumps(row, ensure_ascii=False)
            ).strip()
            if ts:
                snippet = f"[{corp_label} | {ts}] {snippet}"
            else:
                snippet = f"[{corp_label}] {snippet}"
            items.append(
                {
                    "source": f"dingtalk://{tool_name}/{title[:40]}",
                    "heading": title,
                    "snippet": snippet,
                    "external_url": str(row.get("url") or row.get("documentUrl") or "").strip(),
                }
            )

        if not items and isinstance(raw, dict) and isinstance(raw.get("content"), dict):
            c_obj = raw["content"]
            md_txt = _strip_inline_html_wrappers(str(c_obj.get("markdown") or c_obj.get("text") or "")).strip()
            if md_txt:
                c_title = str(c_obj.get("title") or tool_name).strip()
                items.append(
                    {
                        "source": f"dingtalk://{tool_name}/{c_title[:40]}",
                        "heading": c_title,
                        "snippet": f"[{corp_label}] {md_txt}",
                        "external_url": str(c_obj.get("docUrl") or c_obj.get("url") or "").strip(),
                    }
                )

        fallback_text = ""
        if not items and raw:
            fallback_text = f"[{corp_label}] " + (
                raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
            )
        return {"items": items, "text": fallback_text}

    def lint_registered_vault(self, vault_id: str) -> dict[str, Any]:
        vpath = self.get_vault_path(vault_id)
        return lint_vault(vpath)

    def _start_remote_sync_loop(self) -> None:
        with self._job_lock:
            if self._closed or (self._remote_sync_thread is not None and self._remote_sync_thread.is_alive()):
                return

            def _remote_sync_loop() -> None:
                while not self._remote_sync_stop.wait(self._remote_sync_interval_sec):
                    if self._closed:
                        return
                    try:
                        self.sync_remote_gateways(sync_clients=True, timeout=3.0)
                    except Exception:
                        pass

            t = threading.Thread(
                target=_remote_sync_loop,
                name="wctx-remote-sync",
                daemon=True,
            )
            self._remote_sync_thread = t
            t.start()

    def _auto_sync_clients_for_discovered_remotes(self, added_vault_ids: list[str]) -> list[dict[str, Any]]:
        if not added_vault_ids:
            return []
        results: list[dict[str, Any]] = []
        try:
            connected = [
                c
                for c in inspect_all_clients(home=self.client_home)
                if c.get("installed") and c.get("configured_servers")
            ]
        except Exception:
            return []
        for c in connected:
            cid = str(c.get("id") or "").strip()
            cfg_srvs = c.get("configured_servers") or {}
            if not cid or not isinstance(cfg_srvs, dict):
                continue
            try:
                if "wiki-kb" in cfg_srvs:
                    desired = self.build_desired_client_servers(mode="auto", topology="hub")
                else:
                    uses_bridge = any(
                        isinstance(info, dict) and str(info.get("mode") or "").lower() == "bridge"
                        for info in cfg_srvs.values()
                    )
                    eff_mode = "bridge" if uses_bridge else "auto"
                    desired = self.build_desired_client_servers(
                        vault_ids=list(added_vault_ids),
                        mode=eff_mode,
                        include_memory=False,
                        topology="legacy",
                    )
                res = sync_client_mcp_config(
                    cid,
                    desired,
                    remove_unlisted_wctx=False,
                    home=self.client_home,
                    config_dir=self.config_dir,
                )
                results.append(res)
            except Exception:
                pass
        return results

    def sync_remote_gateways(
        self,
        *,
        pre_probed: dict[tuple[str, str], tuple[dict[str, Any] | None, str]] | None = None,
        sync_clients: bool = True,
        timeout: float = 3.0,
    ) -> dict[str, Any]:
        """Reconcile connected remote gateways and auto-sync newly discovered vaults to connected AI clients."""
        rt_asst = self._resolve_assistant_llm_runtime()
        res = reconcile_remote_gateways_in_config(
            self.config_dir,
            pre_probed=pre_probed,
            timeout=timeout,
            assistant_runtime={
                "base_url": str(rt_asst.get("base_url") or ""),
                "model": str(rt_asst.get("model") or ""),
            },
        )
        now_m = time.monotonic()
        for k, val in (res.get("probed") or {}).items():
            self._remote_probe_cache[k] = (now_m, val[0], val[1])
        added = list(res.get("added") or [])
        revoked = list(res.get("revoked") or [])
        restored = list(res.get("restored") or [])
        client_sync: list[dict[str, Any]] = []
        if sync_clients:
            for vid in revoked:
                client_sync.extend(
                    remove_vault_from_configured_clients(
                        vid,
                        home=self.client_home,
                        config_dir=self.config_dir,
                    )
                )
            to_sync = list(dict.fromkeys([*added, *restored]))
            if to_sync:
                client_sync.extend(self._auto_sync_clients_for_discovered_remotes(to_sync))
        return {
            "added": added,
            "updated": list(res.get("updated") or []),
            "revoked": revoked,
            "restored": restored,
            "client_sync": client_sync,
        }

    def connect_remote_gateway(
        self,
        *,
        gateway_url: str,
        token: str,
        selected_remote_ids: list[str] | None = None,
        sync_clients: bool = False,
    ) -> dict[str, Any]:
        """Connect to Computer A's gateway, register authorized remote vaults, and optionally auto-sync AI clients."""
        probed = probe_remote_gateway(gateway_url, token)
        base = probed["gateway_url"]
        clean_tok = token.strip()
        avail = probed["vaults"]
        if not avail:
            raise ValueError("连接网关成功，但该令牌下暂无任何授权可见的知识库")

        wanted_set = {str(x).strip() for x in (selected_remote_ids or []) if str(x).strip()}
        chosen = [v for v in avail if not wanted_set or v["remote_vault_id"] in wanted_set]
        if not chosen:
            raise ValueError("请至少勾选一个要接入的远程知识库")

        rt_asst = self._resolve_assistant_llm_runtime()
        cur_base = str(rt_asst.get("base_url") or "").strip().rstrip("/")
        cur_model = str(rt_asst.get("model") or "").strip()
        cur_local = bool(cur_base and is_local_llm_url(cur_base))

        def _mut_connect(tx: _StateTx) -> list[dict[str, Any]]:
            data = tx.console
            vaults = list(data.get("vaults") or [])
            rem_doc = tx.remotes if isinstance(tx.remotes, dict) else {"version": 2, "credentials": {}, "nodes": {}}
            rem_nodes = rem_doc.get("nodes") if isinstance(rem_doc.get("nodes"), dict) else {}
            matched_inst_id = _resolve_remote_instance_id(base, vaults, rem_nodes)
            creds = dict(rem_doc.get("credentials") or {})
            existing_ids = {str(v.get("id")) for v in vaults if isinstance(v, dict)}
            out_conn: list[dict[str, Any]] = []

            for rv in chosen:
                rvid = rv["remote_vault_id"]
                existing_entry = next(
                    (
                        v
                        for v in vaults
                        if isinstance(v, dict)
                        and v.get("kind") == "remote"
                        and str(v.get("gateway_url") or "").rstrip("/") == base
                        and str(v.get("remote_vault_id") or v.get("id")) == rvid
                    ),
                    None,
                )
                if existing_entry is not None:
                    local_id = str(existing_entry["id"])
                    existing_entry.pop("disconnected", None)
                    existing_entry.pop("disconnected_at", None)
                    existing_entry.pop("access_revoked", None)
                    existing_entry.pop("access_revoked_at", None)
                    existing_entry.pop("access_revoked_reason", None)
                    existing_entry.update({
                        "name": rv["name"],
                        "layout": rv["layout"],
                        "gateway_url": base,
                        "remote_uid": probed["uid"],
                        "remote_groups": probed["groups"],
                        "cached_docs": rv["docs"],
                        "cached_sections": rv["sections"],
                        "cached_sensitive": bool(rv.get("sensitive") is True),
                        "cached_vault_llm_egress": str(rv.get("vault_llm_egress") or rv.get("llm_egress") or "undeclared"),
                        "cached_llm_egress": str(rv.get("llm_egress") or "undeclared"),
                        "cached_domain_profile": dict(rv.get("domain_profile") or {}),
                        "cached_supports_search": bool(rv.get("supports_search") is True),
                        "cached_supports_visual": bool(rv.get("supports_visual") is True),
                        "cached_generated_at": str(rv.get("generated_at") or ""),
                    })
                    if matched_inst_id and not str(existing_entry.get("instance_id") or "").strip():
                        existing_entry["instance_id"] = matched_inst_id
                    is_sens = bool(rv.get("sensitive") is True)
                    eff_egress = resolve_effective_llm_egress(
                        str(rv.get("llm_egress") or ""),
                        vault_sensitive=is_sens,
                    )
                    if (eff_egress == "allow" and not is_sens) or (eff_egress == "only_local" and cur_local):
                        _enable_vault_in_tx(tx, local_id, base_url=cur_base, model=cur_model)
                else:
                    if rvid not in existing_ids:
                        local_id = rvid
                    else:
                        local_id = _slugify_vault_id(f"{rvid}-remote", existing_ids)
                    existing_ids.add(local_id)
                    new_rec: dict[str, Any] = {
                        "id": local_id,
                        "kind": "remote",
                        "remote_vault_id": rvid,
                        "name": rv["name"],
                        "layout": rv["layout"],
                        "gateway_url": base,
                        "remote_uid": probed["uid"],
                        "remote_groups": probed["groups"],
                        "cached_docs": rv["docs"],
                        "cached_sections": rv["sections"],
                        "cached_sensitive": bool(rv.get("sensitive") is True),
                        "cached_vault_llm_egress": str(rv.get("vault_llm_egress") or rv.get("llm_egress") or "undeclared"),
                        "cached_llm_egress": str(rv.get("llm_egress") or "undeclared"),
                        "cached_domain_profile": dict(rv.get("domain_profile") or {}),
                        "cached_supports_search": bool(rv.get("supports_search") is True),
                        "cached_supports_visual": bool(rv.get("supports_visual") is True),
                        "cached_generated_at": str(rv.get("generated_at") or ""),
                        "added_at": _now_iso(),
                    }
                    if matched_inst_id:
                        new_rec["instance_id"] = matched_inst_id
                    vaults.append(new_rec)
                    is_sens = bool(rv.get("sensitive") is True)
                    eff_egress = resolve_effective_llm_egress(
                        str(rv.get("llm_egress") or ""),
                        vault_sensitive=is_sens,
                    )
                    if (eff_egress == "allow" and not is_sens) or (eff_egress == "only_local" and cur_local):
                        _enable_vault_in_tx(tx, local_id, base_url=cur_base, model=cur_model)
                creds[local_id] = {"token": clean_tok, "updated_at": _now_iso()}
                out_conn.append({
                    "id": local_id,
                    "remote_vault_id": rvid,
                    "name": rv["name"],
                    "mcp_url": f"{base}/mcp/{rvid}",
                })

            data["vaults"] = vaults
            rem_doc["credentials"] = creds
            if isinstance(rem_doc.get("ignored_remote_vaults"), dict) and base in rem_doc["ignored_remote_vaults"]:
                connected_rvids = {str(c.get("remote_vault_id") or "") for c in out_conn}
                left = [
                    str(x).strip()
                    for x in (rem_doc["ignored_remote_vaults"].get(base) or [])
                    if str(x).strip() and str(x).strip() not in connected_rvids
                ]
                if left:
                    rem_doc["ignored_remote_vaults"][base] = left
                else:
                    rem_doc["ignored_remote_vaults"].pop(base, None)
                    if not rem_doc["ignored_remote_vaults"]:
                        rem_doc.pop("ignored_remote_vaults", None)
            tx.remotes = rem_doc
            tx.save_remotes = True
            return out_conn

        connected = self._mutate_state(_mut_connect, touch_remotes=True)

        client_sync_results: list[dict[str, Any]] = []
        if sync_clients:
            installed_clients = [c for c in inspect_all_clients(home=self.client_home) if c.get("installed")]
            for c in installed_clients:
                cid = str(c["id"])
                desired = self._build_preserving_client_servers(c, restrict_to_existing=False)
                client_sync_results.append(
                    sync_client_mcp_config(
                        cid,
                        desired,
                        remove_unlisted_wctx=False,
                        home=self.client_home,
                        config_dir=self.config_dir,
                    )
                )

        return {
            "gateway_url": base,
            "uid": probed["uid"],
            "groups": probed["groups"],
            "connected_vaults": connected,
            "client_sync": client_sync_results,
        }

    def update_remote_vault(
        self,
        vault_id: str,
        *,
        gateway_url: str | None = None,
        token: str | None = None,
        sync_clients: bool = True,
    ) -> dict[str, Any]:
        rec = self.get_vault_record(vault_id)
        if rec.get("kind") != "remote":
            raise ValueError(f"'{vault_id}' 不是远程知识库")
        old_base = str(rec.get("gateway_url") or "").strip().rstrip("/")
        old_tok = self.get_remote_token(vault_id)
        new_base = normalize_gateway_url(gateway_url or old_base)
        new_tok = (token or "").strip() or old_tok
        if not new_tok:
            raise ValueError("请提供有效的访问密钥")

        probed = probe_remote_gateway(new_base, new_tok)
        rvid = str(rec.get("remote_vault_id") or vault_id)
        matched = next((v for v in probed["vaults"] if v["remote_vault_id"] == rvid), None)
        if matched is None:
            raise ValueError(f"新网关或令牌下无权访问知识库 '{rvid}'")

        def _mut_upd_remote(tx: _StateTx) -> None:
            for v in tx.console.get("vaults") or []:
                if isinstance(v, dict) and str(v.get("id")) == vault_id:
                    v.pop("disconnected", None)
                    v.pop("disconnected_at", None)
                    v.pop("access_revoked", None)
                    v.pop("access_revoked_at", None)
                    v.pop("access_revoked_reason", None)
                    v.update({
                        "gateway_url": new_base,
                        "name": matched["name"],
                        "layout": matched["layout"],
                        "remote_uid": probed["uid"],
                        "remote_groups": probed["groups"],
                        "cached_docs": matched["docs"],
                        "cached_sections": matched["sections"],
                        "cached_sensitive": bool(matched.get("sensitive") is True),
                        "cached_vault_llm_egress": str(matched.get("vault_llm_egress") or matched.get("llm_egress") or "undeclared"),
                        "cached_llm_egress": str(matched.get("llm_egress") or "undeclared"),
                        "cached_domain_profile": dict(matched.get("domain_profile") or {}),
                        "cached_supports_search": bool(matched.get("supports_search") is True),
                        "cached_supports_visual": bool(matched.get("supports_visual") is True),
                    })
            rem_doc = tx.remotes if isinstance(tx.remotes, dict) else {"version": 2, "credentials": {}, "nodes": {}}
            rem_doc.setdefault("credentials", {})[vault_id] = {"token": new_tok, "updated_at": _now_iso()}
            inst_id = str(rec.get("instance_id") or "").strip()
            if inst_id and isinstance(rem_doc.get("nodes"), dict) and inst_id in rem_doc["nodes"]:
                node = rem_doc["nodes"][inst_id]
                if isinstance(node, dict):
                    urls = [str(u).rstrip("/") for u in (node.get("urls") or []) if str(u).strip()]
                    if new_base not in urls:
                        urls.insert(0, new_base)
                    node["urls"] = urls
                    node["active_url"] = new_base
                    node["last_seen_at"] = _now_iso()
            tx.remotes = rem_doc
            tx.save_remotes = True

        self._mutate_state(_mut_upd_remote, touch_remotes=True)

        if old_base or old_tok:
            self._remote_probe_cache.pop((old_base, old_tok), None)
        self._remote_probe_cache[(new_base, new_tok)] = (time.monotonic(), probed, "")

        client_sync_results: list[dict[str, Any]] = []
        if sync_clients:
            installed_ids = [c["id"] for c in inspect_all_clients(home=self.client_home) if c["installed"]]
            if installed_ids:
                desired = self.build_desired_client_servers(vault_ids=[vault_id], mode="auto")
                client_sync_results = [
                    sync_client_mcp_config(
                        cid,
                        desired,
                        remove_unlisted_wctx=False,
                        home=self.client_home,
                        config_dir=self.config_dir,
                    )
                    for cid in installed_ids
                ]

        return {
            "vault_id": vault_id,
            "gateway_url": new_base,
            "uid": probed["uid"],
            "groups": probed["groups"],
            "docs": matched["docs"],
            "sections": matched["sections"],
            "token_masked": _mask_token(new_tok),
            "client_sync": client_sync_results,
        }

    def test_remote_vault(self, vault_id: str) -> dict[str, Any]:
        """Actively test connectivity & token validity for a registered remote vault."""
        rec = self.get_vault_record(vault_id)
        if rec.get("kind") != "remote":
            raise ValueError(f"'{vault_id}' 不是远程知识库")
        gw = str(rec.get("gateway_url") or "").strip().rstrip("/")
        rvid = str(rec.get("remote_vault_id") or vault_id).strip()
        if _is_remote_disconnected(rec):
            return {
                "ok": False,
                "vault_id": vault_id,
                "gateway_url": gw,
                "latency_ms": 0.0,
                "error": "该远程知识库已手动断开，请点击「一键重连」",
            }
        tok = self.get_remote_token(vault_id)
        if not gw:
            return {"ok": False, "vault_id": vault_id, "gateway_url": "", "latency_ms": 0.0, "error": "未指定网关地址"}
        if not tok:
            return {"ok": False, "vault_id": vault_id, "gateway_url": gw, "latency_ms": 0.0, "error": "未配置访问令牌"}

        t0 = time.monotonic()
        try:
            probed = probe_remote_gateway(gw, tok, timeout=4.0)
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            self._remote_probe_cache[(gw, tok)] = (time.monotonic(), probed, "")
        except Exception as exc:
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            self._remote_probe_cache[(gw, tok)] = (time.monotonic(), None, str(exc))
            return {
                "ok": False,
                "vault_id": vault_id,
                "gateway_url": gw,
                "latency_ms": latency_ms,
                "error": str(exc),
            }

        matched = next((rv for rv in probed.get("vaults", []) if rv.get("remote_vault_id") == rvid), None)
        if matched is None:
            try:
                self.sync_remote_gateways(pre_probed={(gw, tok): (probed, "")}, sync_clients=True)
            except Exception:
                pass
            raw_av = probed.get("allowed_vaults")
            av_list = [str(x).strip() for x in raw_av if str(x).strip()] if isinstance(raw_av, list) else []
            if av_list and "*" not in av_list and rvid not in av_list:
                err_txt = "服务端令牌已收回该知识库的访问权限"
            else:
                err_txt = f"远端网关未授权或不存在知识库 '{rvid}'"
            return {
                "ok": False,
                "vault_id": vault_id,
                "gateway_url": gw,
                "uid": probed.get("uid", ""),
                "latency_ms": latency_ms,
                "error": err_txt,
            }

        def _mut_test_remote(tx: _StateTx) -> bool:
            changed = False
            was_revoked = False
            for v in tx.console.get("vaults") or []:
                if isinstance(v, dict) and str(v.get("id")) == vault_id:
                    if bool(v.get("access_revoked")):
                        v.pop("access_revoked", None)
                        v.pop("access_revoked_at", None)
                        v.pop("access_revoked_reason", None)
                        was_revoked = True
                    v.update({
                        "name": matched["name"],
                        "layout": matched["layout"],
                        "remote_uid": probed["uid"],
                        "remote_groups": probed["groups"],
                        "cached_docs": matched["docs"],
                        "cached_sections": matched["sections"],
                        "cached_sensitive": bool(matched.get("sensitive") is True),
                        "cached_vault_llm_egress": str(matched.get("vault_llm_egress") or matched.get("llm_egress") or "undeclared"),
                        "cached_llm_egress": str(matched.get("llm_egress") or "undeclared"),
                        "cached_domain_profile": dict(matched.get("domain_profile") or {}),
                        "cached_supports_search": bool(matched.get("supports_search") is True),
                        "cached_supports_visual": bool(matched.get("supports_visual") is True),
                    })
                    changed = True
            tx.save_console = changed
            return was_revoked

        was_revoked_now_ok = self._mutate_state(_mut_test_remote)
        if was_revoked_now_ok:
            try:
                self._auto_sync_clients_for_discovered_remotes([vault_id])
            except Exception:
                pass

        return {
            "ok": True,
            "vault_id": vault_id,
            "gateway_url": gw,
            "uid": probed["uid"],
            "groups": probed["groups"],
            "docs": matched["docs"],
            "sections": matched["sections"],
            "latency_ms": latency_ms,
            "error": "",
        }

    def disconnect_remote_vault(
        self,
        vault_id: str,
        *,
        sync_clients: bool = True,
    ) -> dict[str, Any]:
        """Soft-disconnect a remote vault: keep record & saved credentials, hide from active tools/hub."""
        disconnected_at = _now_iso()

        def _mut_disconnect(tx: _StateTx) -> dict[str, Any]:
            target: dict[str, Any] | None = None
            for v in tx.console.get("vaults") or []:
                if isinstance(v, dict) and str(v.get("id")) == vault_id:
                    target = v
                    break
            if target is None:
                tx.save_console = False
                raise KeyError(f"Unknown vault '{vault_id}'")
            if target.get("kind") != "remote":
                tx.save_console = False
                raise ValueError(f"'{vault_id}' 不是远程知识库")
            target["disconnected"] = True
            target["disconnected_at"] = disconnected_at
            target.pop("access_revoked", None)
            target.pop("access_revoked_at", None)
            target.pop("access_revoked_reason", None)
            asst = tx.console.get("assistant")
            if isinstance(asst, dict):
                ev = asst.get("enabled_vaults")
                if isinstance(ev, dict):
                    ev.pop(vault_id, None)
            return dict(target)

        self._mutate_state(_mut_disconnect, touch_remotes=False)

        client_sync_results: list[dict[str, Any]] = []
        if sync_clients:
            client_sync_results = remove_vault_from_configured_clients(
                vault_id,
                home=self.client_home,
                config_dir=self.config_dir,
            )

        return {
            "vault_id": vault_id,
            "disconnected": True,
            "disconnected_at": disconnected_at,
            "client_sync": client_sync_results,
        }

    def reconnect_remote_vault(
        self,
        vault_id: str,
        *,
        sync_clients: bool = True,
    ) -> dict[str, Any]:
        """Reconnect a soft-disconnected remote vault using its saved gateway URL & token."""
        rec = self.get_vault_record(vault_id)
        if rec.get("kind") != "remote":
            raise ValueError(f"'{vault_id}' 不是远程知识库")
        gw = str(rec.get("gateway_url") or "").strip().rstrip("/")
        rvid = str(rec.get("remote_vault_id") or vault_id).strip()
        tok = self.get_remote_token(vault_id)
        if not gw:
            raise ValueError("缺少远程网关地址，请点击「更新密钥 / 地址」重新配置")
        if not tok:
            raise ValueError("缺少访问密钥，请点击「更新密钥 / 地址」重新配置")

        probed = probe_remote_gateway(gw, tok, timeout=5.0)
        matched = next((v for v in probed["vaults"] if v["remote_vault_id"] == rvid), None)
        if matched is None:
            raise ValueError(f"远端网关未授权或不存在知识库 '{rvid}'，请检查密钥或联系提供端")

        rt_asst = self._resolve_assistant_llm_runtime()
        cur_base = str(rt_asst.get("base_url") or "").strip().rstrip("/")
        cur_model = str(rt_asst.get("model") or "").strip()
        cur_local = bool(cur_base and is_local_llm_url(cur_base))

        def _mut_reconnect(tx: _StateTx) -> None:
            target: dict[str, Any] | None = None
            for v in tx.console.get("vaults") or []:
                if isinstance(v, dict) and str(v.get("id")) == vault_id:
                    target = v
                    break
            if target is None:
                tx.save_console = False
                raise KeyError(f"Unknown vault '{vault_id}'")
            target.pop("disconnected", None)
            target.pop("disconnected_at", None)
            target.pop("access_revoked", None)
            target.pop("access_revoked_at", None)
            target.pop("access_revoked_reason", None)
            target.update({
                "name": matched["name"],
                "layout": matched["layout"],
                "gateway_url": gw,
                "remote_uid": probed["uid"],
                "remote_groups": probed["groups"],
                "cached_docs": matched["docs"],
                "cached_sections": matched["sections"],
                "cached_sensitive": bool(matched.get("sensitive") is True),
                "cached_vault_llm_egress": str(matched.get("vault_llm_egress") or matched.get("llm_egress") or "undeclared"),
                "cached_llm_egress": str(matched.get("llm_egress") or "undeclared"),
                "cached_domain_profile": dict(matched.get("domain_profile") or {}),
                "cached_supports_search": bool(matched.get("supports_search") is True),
                "cached_supports_visual": bool(matched.get("supports_visual") is True),
                "cached_generated_at": str(matched.get("generated_at") or ""),
            })
            is_sens = bool(matched.get("sensitive") is True)
            eff_egress = resolve_effective_llm_egress(
                str(matched.get("llm_egress") or ""),
                vault_sensitive=is_sens,
            )
            if (eff_egress == "allow" and not is_sens) or (eff_egress == "only_local" and cur_local):
                _enable_vault_in_tx(tx, vault_id, base_url=cur_base, model=cur_model)
            rem_doc = tx.remotes
            if isinstance(rem_doc, dict) and isinstance(rem_doc.get("ignored_remote_vaults"), dict) and gw in rem_doc["ignored_remote_vaults"]:
                left = [
                    str(x).strip()
                    for x in (rem_doc["ignored_remote_vaults"].get(gw) or [])
                    if str(x).strip() and str(x).strip() != rvid
                ]
                if left:
                    rem_doc["ignored_remote_vaults"][gw] = left
                else:
                    rem_doc["ignored_remote_vaults"].pop(gw, None)
                    if not rem_doc["ignored_remote_vaults"]:
                        rem_doc.pop("ignored_remote_vaults", None)
                tx.save_remotes = True

        self._mutate_state(_mut_reconnect, touch_remotes=True)
        self._remote_probe_cache[(gw, tok)] = (time.monotonic(), probed, "")

        client_sync_results: list[dict[str, Any]] = []
        if sync_clients:
            client_sync_results = self._auto_sync_clients_for_discovered_remotes([vault_id])

        return {
            "vault_id": vault_id,
            "gateway_url": gw,
            "uid": probed["uid"],
            "groups": probed["groups"],
            "docs": matched["docs"],
            "sections": matched["sections"],
            "disconnected": False,
            "client_sync": client_sync_results,
        }

    def batch_disconnect_remote_vaults(
        self,
        vault_ids: list[str],
        *,
        sync_clients: bool = True,
    ) -> dict[str, Any]:
        """Soft-disconnect multiple remote vaults atomically while preserving saved credentials."""
        clean_ids: list[str] = []
        seen: set[str] = set()
        for raw in vault_ids or []:
            vid = str(raw or "").strip()
            if vid and vid not in seen:
                seen.add(vid)
                clean_ids.append(vid)
        disconnected_at = _now_iso()
        if not clean_ids:
            return {"disconnected_ids": [], "count": 0, "disconnected_at": disconnected_at, "client_sync": []}

        def _mut_batch_disconnect(tx: _StateTx) -> list[str]:
            hit: list[str] = []
            want = set(clean_ids)
            asst = tx.console.get("assistant")
            ev = asst.get("enabled_vaults") if isinstance(asst, dict) else None
            for v in tx.console.get("vaults") or []:
                if not isinstance(v, dict):
                    continue
                vid = str(v.get("id") or "").strip()
                if vid not in want or v.get("kind") != "remote":
                    continue
                v["disconnected"] = True
                v["disconnected_at"] = disconnected_at
                v.pop("access_revoked", None)
                v.pop("access_revoked_at", None)
                v.pop("access_revoked_reason", None)
                if isinstance(ev, dict):
                    ev.pop(vid, None)
                hit.append(vid)
            if not hit:
                tx.save_console = False
            return hit

        disconnected_ids = self._mutate_state(_mut_batch_disconnect, touch_remotes=False)
        client_sync_results: list[dict[str, Any]] = []
        if sync_clients and disconnected_ids:
            for vid in disconnected_ids:
                client_sync_results = remove_vault_from_configured_clients(
                    vid,
                    home=self.client_home,
                    config_dir=self.config_dir,
                )

        return {
            "disconnected_ids": disconnected_ids,
            "count": len(disconnected_ids),
            "disconnected_at": disconnected_at,
            "client_sync": client_sync_results,
        }

    def batch_reconnect_remote_vaults(
        self,
        vault_ids: list[str],
        *,
        sync_clients: bool = True,
    ) -> dict[str, Any]:
        """Reconnect multiple remote vaults, probing each unique (gateway_url, token) pair once."""
        clean_ids: list[str] = []
        seen: set[str] = set()
        for raw in vault_ids or []:
            vid = str(raw or "").strip()
            if vid and vid not in seen:
                seen.add(vid)
                clean_ids.append(vid)
        if not clean_ids:
            return {"reconnected_ids": [], "failed": [], "count": 0, "client_sync": []}

        targets: dict[str, tuple[str, str, str]] = {}
        failed: list[dict[str, str]] = []
        unique_pairs: set[tuple[str, str]] = set()
        with self._lock:
            cdata = self._load_console_data()
            creds = dict(self._load_remotes_doc().get("credentials") or {})
            vmap = {
                str(v.get("id") or "").strip(): v
                for v in (cdata.get("vaults") or [])
                if isinstance(v, dict)
            }
        for vid in clean_ids:
            rec = vmap.get(vid)
            if rec is None or rec.get("kind") != "remote":
                failed.append({"vault_id": vid, "error": f"'{vid}' 不是已登记的远程知识库"})
                continue
            gw = str(rec.get("gateway_url") or "").strip().rstrip("/")
            rvid = str(rec.get("remote_vault_id") or vid).strip()
            tok = str((creds.get(vid) or {}).get("token") or "").strip()
            if not gw:
                failed.append({"vault_id": vid, "error": "缺少远程网关地址"})
                continue
            if not tok:
                failed.append({"vault_id": vid, "error": "缺少访问密钥"})
                continue
            targets[vid] = (gw, tok, rvid)
            unique_pairs.add((gw, tok))

        probed_ok: dict[tuple[str, str], dict[str, Any]] = {}
        probe_errs: dict[tuple[str, str], str] = {}
        for gw, tok in unique_pairs:
            try:
                res_p = probe_remote_gateway(gw, tok, timeout=5.0)
                probed_ok[(gw, tok)] = res_p
                self._remote_probe_cache[(gw, tok)] = (time.monotonic(), res_p, "")
            except Exception as exc:
                probe_errs[(gw, tok)] = str(exc)

        rt_asst = self._resolve_assistant_llm_runtime()
        cur_base = str(rt_asst.get("base_url") or "").strip().rstrip("/")
        cur_model = str(rt_asst.get("model") or "").strip()
        cur_local = bool(cur_base and is_local_llm_url(cur_base))

        matched_by_vid: dict[str, tuple[str, dict[str, Any], dict[str, Any]]] = {}
        for vid, (gw, tok, rvid) in targets.items():
            if (gw, tok) in probe_errs:
                failed.append({"vault_id": vid, "error": probe_errs[(gw, tok)]})
                continue
            probed = probed_ok[(gw, tok)]
            matched = next((v for v in probed["vaults"] if v["remote_vault_id"] == rvid), None)
            if matched is None:
                failed.append({"vault_id": vid, "error": f"远端网关未授权或不存在知识库 '{rvid}'"})
                continue
            matched_by_vid[vid] = (gw, probed, matched)

        reconnected_ids: list[str] = []
        if matched_by_vid:
            def _mut_batch_reconnect(tx: _StateTx) -> list[str]:
                hit: list[str] = []
                rem_doc = tx.remotes
                ignored_map = rem_doc.get("ignored_remote_vaults") if isinstance(rem_doc, dict) else None
                for v in tx.console.get("vaults") or []:
                    if not isinstance(v, dict):
                        continue
                    vid = str(v.get("id") or "").strip()
                    if vid not in matched_by_vid:
                        continue
                    gw, probed, matched = matched_by_vid[vid]
                    rvid = str(v.get("remote_vault_id") or vid).strip()
                    v.pop("disconnected", None)
                    v.pop("disconnected_at", None)
                    v.pop("access_revoked", None)
                    v.pop("access_revoked_at", None)
                    v.pop("access_revoked_reason", None)
                    v.update({
                        "name": matched["name"],
                        "layout": matched["layout"],
                        "gateway_url": gw,
                        "remote_uid": probed["uid"],
                        "remote_groups": probed["groups"],
                        "cached_docs": matched["docs"],
                        "cached_sections": matched["sections"],
                        "cached_sensitive": bool(matched.get("sensitive") is True),
                        "cached_vault_llm_egress": str(matched.get("vault_llm_egress") or matched.get("llm_egress") or "undeclared"),
                        "cached_llm_egress": str(matched.get("llm_egress") or "undeclared"),
                        "cached_domain_profile": dict(matched.get("domain_profile") or {}),
                        "cached_supports_search": bool(matched.get("supports_search") is True),
                        "cached_supports_visual": bool(matched.get("supports_visual") is True),
                        "cached_generated_at": str(matched.get("generated_at") or ""),
                    })
                    is_sens = bool(matched.get("sensitive") is True)
                    eff_egress = resolve_effective_llm_egress(
                        str(matched.get("llm_egress") or ""),
                        vault_sensitive=is_sens,
                    )
                    if (eff_egress == "allow" and not is_sens) or (eff_egress == "only_local" and cur_local):
                        _enable_vault_in_tx(tx, vid, base_url=cur_base, model=cur_model)
                    if isinstance(ignored_map, dict) and gw in ignored_map:
                        left = [
                            str(x).strip()
                            for x in (ignored_map.get(gw) or [])
                            if str(x).strip() and str(x).strip() != rvid
                        ]
                        if left:
                            ignored_map[gw] = left
                        else:
                            ignored_map.pop(gw, None)
                            if not ignored_map:
                                rem_doc.pop("ignored_remote_vaults", None)
                        tx.save_remotes = True
                    hit.append(vid)
                if not hit:
                    tx.save_console = False
                return hit

            reconnected_ids = self._mutate_state(_mut_batch_reconnect, touch_remotes=True)

        client_sync_results: list[dict[str, Any]] = []
        if sync_clients and reconnected_ids:
            client_sync_results = self._auto_sync_clients_for_discovered_remotes(reconnected_ids)

        return {
            "reconnected_ids": reconnected_ids,
            "failed": failed,
            "count": len(reconnected_ids),
            "client_sync": client_sync_results,
        }

    def get_memory_mcp_enabled(self) -> bool:
        data = self._load_console_data()
        if "memory_mcp_enabled" not in data:
            return True
        return bool(data.get("memory_mcp_enabled"))

    def set_memory_mcp_enabled(self, enabled: bool) -> dict[str, Any]:
        def _mut(tx: _StateTx) -> None:
            tx.console["memory_mcp_enabled"] = bool(enabled)

        self._mutate_state(_mut)
        return {"memory_mcp_enabled": bool(enabled)}

    def get_client_mcp_topology(self) -> str:
        data = self._load_console_data()
        raw = str(data.get("client_mcp_topology") or "legacy").strip().lower()
        return "hub" if raw == "hub" else "legacy"

    def set_client_mcp_topology(self, topology: str) -> dict[str, Any]:
        clean = str(topology or "").strip().lower()
        if clean not in {"hub", "legacy"}:
            raise ValueError(f"Unsupported client_mcp_topology '{topology}'; expected 'hub' or 'legacy'")

        def _mut(tx: _StateTx) -> None:
            tx.console["client_mcp_topology"] = clean

        self._mutate_state(_mut)
        return {"client_mcp_topology": clean}

    def record_clients_synced(self) -> None:
        def _mut(tx: _StateTx) -> None:
            tx.console["last_synced_engine_version"] = __version__

        self._mutate_state(_mut)

    def _build_preserving_client_servers(
        self,
        client_info: dict[str, Any],
        *,
        restrict_to_existing: bool = False,
    ) -> list[dict[str, Any]]:
        """Build desired client server specs while preserving its active topology (hub/legacy) and mode (bridge/auto)."""
        cfg_srvs = client_info.get("configured_servers") or {}
        if not isinstance(cfg_srvs, dict):
            cfg_srvs = {}
        has_hub = "wiki-kb" in cfg_srvs
        has_legacy_vault = any(
            k not in {"wiki-kb", "wiki-memory", "wiki-dingtalk"}
            for k in cfg_srvs
        )
        if has_hub:
            eff_topo: str | None = "hub"
        elif has_legacy_vault:
            eff_topo = "legacy"
        else:
            eff_topo = None

        uses_bridge = any(
            isinstance(info, dict) and str(info.get("mode") or "").strip().lower() == "bridge"
            for info in cfg_srvs.values()
        )
        eff_mode = "bridge" if uses_bridge else "auto"
        has_mem = "wiki-memory" in cfg_srvs

        if restrict_to_existing and eff_topo == "legacy":
            all_vaults = {
                v["id"]: v
                for v in self.list_vaults_detailed(skip_remote_probe=True)
                if not (v.get("kind") == "remote" and v.get("disconnected"))
            }
            overlap = [k for k in cfg_srvs if k in all_vaults]
            specs: list[dict[str, Any]] = []
            for vid in overlap:
                info_prev = cfg_srvs.get(vid) if isinstance(cfg_srvs.get(vid), dict) else {}
                prev_mode = str(info_prev.get("mode") or "").strip().lower()
                vinfo = all_vaults[vid]
                if vinfo.get("kind") == "remote":
                    v_mode = prev_mode if prev_mode in {"bridge", "http"} else eff_mode
                    specs.extend(self.build_desired_client_servers(vault_ids=[vid], mode=v_mode, include_memory=False, topology="legacy"))
                else:
                    v_mode = prev_mode if prev_mode in {"stdio", "bridge", "http"} else "auto"
                    specs.extend(self.build_desired_client_servers(vault_ids=[vid], mode=v_mode, include_memory=False, topology="legacy"))
            if has_mem:
                default_cfg = (Path.home() / ".wiki-context").expanduser().resolve()
                mem_spec: dict[str, Any] = {"server_name": "wiki-memory", "mode": "memory"}
                if self.config_dir != default_cfg:
                    mem_spec["config_dir"] = str(self.config_dir)
                specs.append(mem_spec)
            return specs
        if restrict_to_existing and eff_topo == "hub":
            return self.build_desired_client_servers(
                mode=eff_mode,
                include_memory=has_mem,
                topology="hub",
            )
        # Non-restricted (e.g. connect_remote_gateway): preserve per-vault mode on existing local/remote entries
        if eff_topo == "legacy" and cfg_srvs:
            all_vaults = {
                v["id"]: v
                for v in self.list_vaults_detailed(skip_remote_probe=True)
                if not (v.get("kind") == "remote" and v.get("disconnected"))
            }
            specs = []
            for vid, vinfo in all_vaults.items():
                info_prev = cfg_srvs.get(vid) if isinstance(cfg_srvs.get(vid), dict) else {}
                prev_mode = str(info_prev.get("mode") or "").strip().lower()
                if vinfo.get("kind") == "remote":
                    v_mode = prev_mode if prev_mode in {"bridge", "http"} else eff_mode
                else:
                    v_mode = prev_mode if prev_mode in {"stdio", "bridge", "http"} else "auto"
                specs.extend(self.build_desired_client_servers(vault_ids=[vid], mode=v_mode, include_memory=False, topology="legacy"))
            if has_mem:
                default_cfg = (Path.home() / ".wiki-context").expanduser().resolve()
                mem_spec = {"server_name": "wiki-memory", "mode": "memory"}
                if self.config_dir != default_cfg:
                    mem_spec["config_dir"] = str(self.config_dir)
                specs.append(mem_spec)
            return specs
        inc_mem = (True if has_mem else (False if cfg_srvs else None))
        return self.build_desired_client_servers(mode=eff_mode, include_memory=inc_mem, topology=eff_topo)

    def auto_reload_after_upgrade(self, *, force: bool = False) -> dict[str, Any]:
        """Auto-reload hot-reloadable configured clients (DSH) once after an engine version change.

        Preserves each client's active topology (`hub`/`legacy`), transport mode (`bridge`/`http`/`stdio`),
        and any unlisted `wiki-context` servers (e.g. not-yet-discovered remotes or `wiki-dingtalk`).
        """
        if os.environ.get("WCTX_DISABLE_AUTO_UPGRADE_SYNC", "").strip().lower() in {"1", "true", "yes", "on"}:
            return {"skipped": True, "reason": "disabled", "reloaded": [], "engine_version": __version__}
        data = self._load_console_data()
        prev_ver = str(data.get("last_synced_engine_version") or "").strip()
        if not force and prev_ver == __version__:
            return {"reloaded": [], "engine_version": __version__, "previous_version": prev_ver, "changed": False}

        clients = inspect_all_clients(home=self.client_home)
        target_clients = [
            c
            for c in clients
            if c.get("installed") and c.get("configured_servers") and c["id"] == "dsh"
        ]
        reloaded: list[str] = []
        if target_clients:
            for c in target_clients:
                cid = str(c["id"])
                try:
                    desired = self._build_preserving_client_servers(c, restrict_to_existing=True)
                    sync_client_mcp_config(
                        cid,
                        desired,
                        remove_unlisted_wctx=False,
                        home=self.client_home,
                        config_dir=self.config_dir,
                    )
                    reloaded.append(cid)
                except Exception:
                    pass

        def _mut(tx: _StateTx) -> None:
            tx.console["last_synced_engine_version"] = __version__
            tx.console["last_auto_reload_at"] = _now_iso()
            tx.console["last_auto_reload_clients"] = reloaded

        self._mutate_state(_mut)
        return {
            "reloaded": reloaded,
            "engine_version": __version__,
            "previous_version": prev_ver,
            "changed": bool(reloaded),
        }

    def get_mcp_engine_status(self) -> dict[str, Any]:
        data = self._load_console_data()
        last_ver = str(data.get("last_synced_engine_version") or "").strip()
        auto_reloaded = [str(x) for x in (data.get("last_auto_reload_clients") or []) if str(x).strip()]
        stale = detect_stale_mcp_processes()
        has_configured = any(
            c.get("installed") and c.get("configured_servers")
            for c in inspect_all_clients(home=self.client_home)
        )
        needs_reload = bool(stale) or (has_configured and bool(last_ver) and last_ver != __version__)
        return {
            "engine_version": __version__,
            "last_synced_engine_version": last_ver,
            "needs_client_reload": needs_reload,
            "stale_process_count": len(stale),
            "stale_processes": stale[:10],
            "auto_reloaded_clients": auto_reloaded,
        }

    def _global_memory_engine(self) -> MemoryEngine:
        return MemoryEngine(self.config_dir / "memory", flat_layout=False, scrub_fn=scrub_secrets)

    def build_desired_client_servers(
        self,
        vault_ids: list[str] | None = None,
        *,
        mode: str = "auto",
        gateway_url: str = "",
        token: str = "",
        include_memory: bool | None = None,
        topology: str | None = None,
    ) -> list[dict[str, Any]]:
        """Build client MCP server specs supporting local, remote, hybrid, and unified hub setups cleanly."""
        all_vaults = {
            v["id"]: v
            for v in self.list_vaults_detailed(skip_remote_probe=True)
            if not (v.get("kind") == "remote" and (v.get("disconnected") or v.get("access_revoked")))
        }
        target_ids = vault_ids if vault_ids is not None else list(all_vaults.keys())
        gw_override = gateway_url.strip().rstrip("/")
        tok_override = token.strip()
        raw_topo = str(topology or "").strip().lower()
        eff_topo = raw_topo if raw_topo in {"hub", "legacy"} else self.get_client_mcp_topology()
        add_mem = self.get_memory_mcp_enabled() if include_memory is None else bool(include_memory)
        default_cfg = (Path.home() / ".wiki-context").expanduser().resolve()

        if eff_topo == "hub" and mode in {"auto", "stdio"}:
            desired_hub: list[dict[str, Any]] = []
            if not (vault_ids is not None and len(vault_ids) == 0):
                hub_spec: dict[str, Any] = {"server_name": "wiki-kb", "mode": "hub"}
                if self.config_dir != default_cfg:
                    hub_spec["config_dir"] = str(self.config_dir)
                desired_hub.append(hub_spec)
            if add_mem:
                mem_spec: dict[str, Any] = {"server_name": "wiki-memory", "mode": "memory"}
                if self.config_dir != default_cfg:
                    mem_spec["config_dir"] = str(self.config_dir)
                desired_hub.append(mem_spec)
            return desired_hub

        desired: list[dict[str, Any]] = []
        for vid in target_ids:
            vinfo = all_vaults.get(vid)
            if not vinfo:
                continue
            if vinfo.get("kind") == "remote":
                eff_tok = tok_override or self.get_remote_token(vid)
                rvid = str(vinfo.get("remote_vault_id") or vid)
                eff_url = f"{gw_override}/mcp/{rvid}" if (mode in {"http", "bridge"} and gw_override) else str(vinfo["mcp_url"])
                desired.append({
                    "server_name": vid,
                    "mode": "bridge" if mode == "bridge" else "http",
                    "url": eff_url,
                    "token": eff_tok,
                })
            elif mode in {"http", "bridge"}:
                desired.append({
                    "server_name": vid,
                    "mode": mode,
                    "url": f"{gw_override}/mcp/{vid}",
                    "token": tok_override,
                })
            else:
                desired.append({
                    "server_name": vid,
                    "mode": "stdio",
                    "vault_path": vinfo["path"],
                })

        if add_mem and mode not in {"http", "bridge"}:
            mem_spec = {"server_name": "wiki-memory", "mode": "memory"}
            if self.config_dir != default_cfg:
                mem_spec["config_dir"] = str(self.config_dir)
            desired.append(mem_spec)
        return desired

    def query_registered_vault(self, vault_id: str, question: str, *, max_tokens: int | None = None) -> dict[str, Any]:
        rec = self.get_vault_record(vault_id)
        if _is_remote_disconnected(rec):
            raise ValueError(f"远程知识库 '{vault_id}' 已断开连接，请先一键重连")
        if _is_remote_access_revoked(rec):
            raise ValueError(f"远程知识库 '{vault_id}' 权限已被服务端收回，恢复授权后将自动重连")
        if rec.get("kind") == "remote":
            gw = str(rec.get("gateway_url") or "").rstrip("/")
            rvid = str(rec.get("remote_vault_id") or vault_id)
            tok = self.get_remote_token(vault_id)
            if not tok:
                raise ValueError(f"远程知识库 '{vault_id}' 缺少访问令牌")
            payload: dict[str, Any] = {"vault": rvid, "question": question}
            if max_tokens:
                payload["max_tokens"] = int(max_tokens)
            return _http_json_request(f"{gw}/v1/context", method="POST", token=tok, payload=payload, timeout=15.0)

        vpath = self.get_vault_path(vault_id)
        svc = self.gateway.services.get(vault_id) or self.gateway.upsert_vault(vault_id, vpath)
        args: dict[str, Any] = {"question": question}
        if max_tokens:
            args["max_tokens"] = int(max_tokens)
        return svc.tool_context(args, principal=Principal(uid="console-admin", groups=("admin",)))

    def remove_vault_detailed(self, vault_id: str, *, cleanup_workspace: bool = False) -> dict[str, Any]:
        """Unregister a vault and optionally clean managed workspace cache while archiving curated Wiki/Memory."""
        def _mut_remove(tx: _StateTx) -> tuple[dict[str, Any] | None, str, str]:
            data = tx.console
            before = list(data.get("vaults") or [])
            after: list[dict[str, Any]] = []
            removed: dict[str, Any] | None = None
            for v in before:
                if isinstance(v, dict) and str(v.get("id")) == vault_id:
                    removed = dict(v)
                else:
                    after.append(v)
            if removed is None:
                tx.save_console = False
                return None, "", ""
            data["vaults"] = after
            data["watched_vaults"] = [x for x in (data.get("watched_vaults") or []) if str(x) != vault_id]
            asst = data.get("assistant")
            if isinstance(asst, dict):
                ev = asst.get("enabled_vaults")
                if isinstance(ev, dict):
                    ev.pop(vault_id, None)
                confs = asst.get("remote_undeclared_confirmations")
                if isinstance(confs, dict):
                    confs.pop(vault_id, None)
            rem_gw = ""
            rem_tok = ""
            rem_doc = tx.remotes
            if isinstance(rem_doc, dict):
                if vault_id in (rem_doc.get("credentials") or {}):
                    rem_gw = str(removed.get("gateway_url") or "").strip().rstrip("/")
                    rem_tok = str((rem_doc["credentials"].get(vault_id) or {}).get("token") or "").strip()
                    rem_doc["credentials"].pop(vault_id, None)
                    tx.save_remotes = True
                if removed.get("kind") == "remote":
                    gw_norm = str(removed.get("gateway_url") or "").strip().rstrip("/")
                    rvid_norm = str(removed.get("remote_vault_id") or vault_id).strip()
                    if gw_norm:
                        has_sibling = any(
                            isinstance(v, dict)
                            and v.get("kind") == "remote"
                            and str(v.get("gateway_url") or "").strip().rstrip("/") == gw_norm
                            for v in after
                        )
                        ignored_map = dict(rem_doc.get("ignored_remote_vaults") or {}) if isinstance(rem_doc.get("ignored_remote_vaults"), dict) else {}
                        if has_sibling:
                            cur_list = [str(x).strip() for x in (ignored_map.get(gw_norm) or []) if str(x).strip()]
                            if rvid_norm and rvid_norm not in cur_list:
                                cur_list.append(rvid_norm)
                            ignored_map[gw_norm] = cur_list
                            rem_doc["ignored_remote_vaults"] = ignored_map
                            tx.save_remotes = True
                        elif gw_norm in ignored_map:
                            ignored_map.pop(gw_norm, None)
                            if ignored_map:
                                rem_doc["ignored_remote_vaults"] = ignored_map
                            else:
                                rem_doc.pop("ignored_remote_vaults", None)
                            tx.save_remotes = True
            return removed, rem_gw, rem_tok

        removed_rec, removed_gw, removed_tok = self._mutate_state(_mut_remove, touch_remotes=True)
        if removed_rec is None:
            return {"removed": False, "workspace_cleaned": False, "archived_to": ""}

        if removed_gw or removed_tok:
            self._remote_probe_cache.pop((removed_gw, removed_tok), None)
        self.gateway.remove_vault(vault_id)
        self._compile_plan_cache.pop(vault_id, None)
        self._refresh_watcher_targets()

        workspace_cleaned = False
        archived_to = ""
        cleanup_error = ""
        if cleanup_workspace and removed_rec.get("kind") != "remote" and removed_rec.get("path"):
            try:
                vpath = Path(str(removed_rec["path"])).expanduser().resolve()
                vdir_root = self.vaults_dir.resolve()
                # Strict safety jail: ONLY clean managed workspaces living strictly inside vaults_dir
                # that point to an external sources_path — NEVER touch user's original source folder!
                if vdir_root in vpath.parents and vpath.is_dir():
                    cfg = VaultConfig.load(vpath)
                    if cfg.sources_path is not None or str(removed_rec.get("source_type") or "") in READONLY_SYNC_SOURCE_TYPES:
                        if cfg.mirrors_root.is_dir() and vpath in cfg.mirrors_root.resolve().parents:
                            shutil.rmtree(cfg.mirrors_root, ignore_errors=True)
                        template_pages = {"知识库总览.md", "Overview.md"}
                        has_curated_wiki = (
                            cfg.wiki_root.is_dir()
                            and any(
                                p.is_file() and p.name not in template_pages
                                for p in cfg.wiki_root.rglob("*.md")
                            )
                        )
                        has_notes = cfg.notes_root.is_dir() and any(cfg.notes_root.rglob("*.md"))
                        if has_curated_wiki or has_notes:
                            ts = slug_shanghai()
                            trash_root = (self.config_dir / ".trash").resolve()
                            trash_root.mkdir(parents=True, exist_ok=True)
                            dest = trash_root / f"{vault_id}-{ts}"
                            shutil.move(str(vpath), str(dest))
                            archived_to = str(dest)
                        else:
                            shutil.rmtree(vpath, ignore_errors=True)
                        workspace_cleaned = True
            except Exception as exc:
                cleanup_error = str(exc)

        out: dict[str, Any] = {
            "removed": True,
            "workspace_cleaned": workspace_cleaned,
            "archived_to": archived_to,
        }
        if cleanup_error:
            out["cleanup_error"] = cleanup_error
        return out

    def unregister_vault(self, vault_id: str, *, cleanup_workspace: bool = False) -> bool:
        return bool(self.remove_vault_detailed(vault_id, cleanup_workspace=cleanup_workspace)["removed"])

    def rename_vault_id(self, old_id: str, new_id: str, *, sync_clients: bool = True) -> dict[str, Any]:
        clean_new = re.sub(r"[^a-zA-Z0-9_-]+", "-", (new_id or "").strip()).strip("-")
        if not clean_new:
            raise ValueError("新的知识库 ID 不能为空（仅限字母、数字、下划线或连字符）")
        if clean_new in {"all", "admin", "*"}:
            raise ValueError(f"'{clean_new}' 为保留字，请使用其他标识（如 wiki、wiki-team）")
        if clean_new == old_id:
            return {"old_id": old_id, "new_id": clean_new, "client_sync": []}

        def _mut_rename(tx: _StateTx) -> Path | None:
            data = tx.console
            vaults = list(data.get("vaults") or [])
            target = next((v for v in vaults if isinstance(v, dict) and str(v.get("id")) == old_id), None)
            if target is None:
                raise KeyError(f"未找到知识库 '{old_id}'")
            if any(isinstance(v, dict) and str(v.get("id")) == clean_new for v in vaults):
                raise ValueError(f"知识库 ID '{clean_new}' 已存在，请更换一个标识")
            target["id"] = clean_new
            lpath: Path | None = None
            if target.get("kind") != "remote" and target.get("path"):
                lpath = Path(str(target["path"])).expanduser().resolve()
            data["vaults"] = vaults
            watched = list(data.get("watched_vaults") or [])
            if old_id in watched:
                data["watched_vaults"] = [clean_new if x == old_id else x for x in watched]

            asst = data.get("assistant")
            if isinstance(asst, dict):
                ev = asst.get("enabled_vaults")
                if isinstance(ev, dict) and old_id in ev:
                    ev[clean_new] = ev.pop(old_id)
                confs = asst.get("remote_undeclared_confirmations")
                if isinstance(confs, dict) and old_id in confs:
                    confs[clean_new] = confs.pop(old_id)

            rem_doc = tx.remotes
            creds = rem_doc.get("credentials") if isinstance(rem_doc, dict) else None
            if isinstance(creds, dict) and old_id in creds:
                creds[clean_new] = creds.pop(old_id)
                tx.save_remotes = True

            tok_doc = tx.tokens
            if isinstance(tok_doc, dict):
                tok_changed = False
                for t in tok_doc.get("tokens") or []:
                    if not isinstance(t, dict):
                        continue
                    av = t.get("allowed_vaults")
                    if isinstance(av, list) and old_id in av:
                        t["allowed_vaults"] = list(dict.fromkeys(clean_new if x == old_id else x for x in av))
                        tok_changed = True
                gv_map = tok_doc.get("group_vaults")
                if isinstance(gv_map, dict):
                    for gname, gvals in list(gv_map.items()):
                        if isinstance(gvals, list) and old_id in gvals:
                            gv_map[gname] = list(dict.fromkeys(clean_new if x == old_id else x for x in gvals))
                            tok_changed = True
                tx.save_tokens = tok_changed
            return lpath

        local_path = self._mutate_state(_mut_rename, touch_remotes=True, touch_tokens=True)

        self.gateway.remove_vault(old_id)
        if local_path is not None and local_path.is_dir():
            self.gateway.upsert_vault(clean_new, local_path)
        self._refresh_watcher_targets()
        self.conversations.rename_vault_id(old_id, clean_new)

        client_sync_results: list[dict[str, Any]] = []
        if sync_clients:
            installed_ids = [c["id"] for c in inspect_all_clients(home=self.client_home) if c["installed"]]
            if installed_ids:
                desired = self.build_desired_client_servers(mode="auto")
                client_sync_results = [
                    sync_client_mcp_config(
                        cid,
                        desired,
                        remove_unlisted_wctx=True,
                        home=self.client_home,
                        config_dir=self.config_dir,
                    )
                    for cid in installed_ids
                ]
        return {"old_id": old_id, "new_id": clean_new, "client_sync": client_sync_results}

    def plan_vault_compile(self, vault_id: str) -> dict[str, Any]:
        vpath = self.get_vault_path(vault_id)
        cfg = VaultConfig.load(vpath)
        eff_skip_csv, eff_rollup = self._effective_compile_flags(cfg)
        plan = plan_compilation(vpath, skip_csv=eff_skip_csv, project_rollup=eff_rollup)
        return {
            "vault_id": vault_id,
            "vault": plan.get("vault", vault_id),
            "uncompiled_sources": plan.get("uncompiled_sources", []),
            "stale_pages": plan.get("stale_pages", []),
            "skipped_reviewed_pages": plan.get("skipped_reviewed_pages", []),
            "skipped_missing_pages": plan.get("skipped_missing_pages", []),
            "active_notes": plan.get("active_notes", []),
            "uncompiled_count": len(plan.get("uncompiled_sources") or []),
            "stale_count": len(plan.get("stale_pages") or []),
            "cluster_count": int(plan.get("cluster_count") or 0),
        }

    def start_compile_job(
        self,
        vault_id: str,
        *,
        max_items: int | None = None,
        trigger: str = "manual",
    ) -> dict[str, Any]:
        vpath = self.get_vault_path(vault_id)
        cfg = VaultConfig.load(vpath)
        if cfg.redaction_state in _PRIVACY_ACTIVE_REDACTION_STATES:
            code = "REDACTION_IN_PROGRESS" if cfg.redaction_state == "pending" else "REDACTION_FAILED"
            raise ConflictError(f"知识库 '{vault_id}' 正在执行脱敏隔离或上次脱敏失败 ({cfg.redaction_state})，禁止编译", code=code)
        rt = self._resolve_llm_runtime()
        if not rt["ready"]:
            if trigger == "manual":
                raise ValueError("尚未配置内置整理智能体的大模型访问令牌 (API Key)，请先在智能体设置中填写")
            return {"job_id": "", "kind": "compile", "vault_id": vault_id, "status": "skipped", "reason": "no_api_key"}

        with self._job_lock:
            existing_jid = self._active_compile_jobs.get(vault_id)
            if existing_jid and existing_jid in self._jobs and self._jobs[existing_jid].get("status") == "running":
                return dict(self._jobs[existing_jid])

        eff_skip_csv, eff_rollup = self._effective_compile_flags(cfg, rt)
        plan = plan_compilation(vpath, skip_csv=eff_skip_csv, project_rollup=eff_rollup)
        pending_total = (
            len(plan.get("uncompiled_sources") or [])
            + len(plan.get("stale_pages") or [])
            + (1 if plan.get("active_notes") else 0)
        )
        if pending_total == 0:
            self._compile_plan_cache.pop(vault_id, None)
            return {
                "job_id": "",
                "kind": "compile",
                "vault_id": vault_id,
                "status": "done",
                "noop": True,
                "result": {
                    "compiled_pages": [],
                    "refreshed_pages": [],
                    "consolidated_notes": [],
                    "skipped_reviewed_pages": list(plan.get("skipped_reviewed_pages") or []),
                    "skipped_missing_pages": list(plan.get("skipped_missing_pages") or []),
                    "noop": True,
                },
            }

        if max_items is not None:
            eff_max = max(0, min(10000, int(max_items)))
        else:
            eff_max = max(0, min(10000, int(rt["max_items_per_run"])))
        job_id = f"job_cmp_{secrets.token_hex(5)}"
        cancel_ev = threading.Event()
        init_total = pending_total if eff_max <= 0 else min(pending_total, eff_max + 1)
        job_rec: dict[str, Any] = {
            "job_id": job_id,
            "kind": "compile",
            "vault_id": vault_id,
            "trigger": trigger,
            "status": "running",
            "started_at": _now_iso(),
            "finished_at": "",
            "progress": {
                "phase": "planning",
                "done": 0,
                "total": init_total,
                "pending_total": pending_total,
                "batch_limit": eff_max,
                "current": "",
                "compiled_count": 0,
                "refreshed_count": 0,
                "failed_count": 0,
            },
            "result": None,
            "error": "",
        }
        with self._job_lock:
            if len(self._jobs) > 100:
                oldest = list(self._jobs.keys())[:20]
                for k in oldest:
                    if self._jobs[k]["status"] != "running":
                        self._jobs.pop(k, None)
                        self._job_cancel_events.pop(k, None)
            self._jobs[job_id] = job_rec
            self._active_compile_jobs[vault_id] = job_id
            self._job_cancel_events[job_id] = cancel_ev

        def _on_progress(prog: dict[str, Any]) -> None:
            with self._job_lock:
                job_rec["progress"] = dict(prog)

        def _worker() -> None:
            try:
                res = compile_vault(
                    vpath,
                    model=rt["model"],
                    base_url=rt["base_url"],
                    api_key=rt["api_key"],
                    protocol=rt["protocol"],
                    max_items=eff_max,
                    workers=rt["workers"],
                    max_tokens=rt["max_tokens"],
                    disable_thinking=rt["disable_thinking"],
                    project_rollup=eff_rollup,
                    skip_csv=eff_skip_csv,
                    on_progress=_on_progress,
                    cancel_event=cancel_ev,
                )
                self.gateway.upsert_vault(vault_id, vpath)
                self._compile_plan_cache.pop(vault_id, None)
                with self._job_lock:
                    job_rec["status"] = "cancelled" if res.get("cancelled") else "done"
                    job_rec["result"] = res
                    job_rec["finished_at"] = _now_iso()
            except Exception as exc:
                with self._job_lock:
                    job_rec["status"] = "failed"
                    job_rec["error"] = str(exc)
                    job_rec["finished_at"] = _now_iso()
            finally:
                with self._job_lock:
                    self._compile_finished_ts[vault_id] = time.monotonic()
                    if self._active_compile_jobs.get(vault_id) == job_id:
                        self._active_compile_jobs.pop(vault_id, None)
                    self._job_cancel_events.pop(job_id, None)
                    if not self._closed and vault_id in self._pending_watcher_resync:
                        self._schedule_resync_timer_locked(vault_id, 1.5)
                    self._job_threads.pop(job_id, None)

        cmp_thread = threading.Thread(target=_worker, name=f"wctx-compile-{vault_id}", daemon=True)
        with self._job_lock:
            self._job_threads[job_id] = cmp_thread
        cmp_thread.start()
        return dict(job_rec)

    def _schedule_resync_timer_locked(self, vault_id: str, delay_sec: float) -> None:
        if self._closed:
            return
        old = self._cooldown_timers.pop(vault_id, None)
        if old is not None:
            try:
                old.cancel()
            except Exception:
                pass
        timer_ref: list[threading.Timer | None] = [None]

        def _fire() -> None:
            self._flush_pending_resync(vault_id, expected_timer=timer_ref[0])

        timer = threading.Timer(max(0.05, float(delay_sec)), _fire)
        timer.daemon = True
        timer_ref[0] = timer
        self._cooldown_timers[vault_id] = timer
        timer.start()

    def _flush_pending_resync(
        self,
        vault_id: str,
        *,
        expected_timer: threading.Timer | None = None,
    ) -> None:
        with self._job_lock:
            if expected_timer is not None:
                if self._cooldown_timers.get(vault_id) is not expected_timer:
                    return
                self._cooldown_timers.pop(vault_id, None)
            else:
                self._cooldown_timers.pop(vault_id, None)
            if self._closed:
                self._pending_watcher_resync.discard(vault_id)
                return
            if vault_id not in self._pending_watcher_resync:
                return
            if vault_id in self._active_compile_jobs or vault_id in self._active_sync_jobs:
                return
            self._pending_watcher_resync.discard(vault_id)
        try:
            self.start_sync_job(
                vault_id,
                force=False,
                trigger="watcher",
                changed_scope="source",
                _bypass_cooldown=True,
            )
        except Exception:
            pass

    def start_sync_job(
        self,
        vault_id: str,
        *,
        force: bool = False,
        trigger: str = "manual",
        changed_scope: str = "all",
        _bypass_cooldown: bool = False,
    ) -> dict[str, Any]:
        vpath_chk = self.get_vault_path(vault_id)
        if vpath_chk.is_dir():
            cfg_chk = VaultConfig.load(vpath_chk)
            if cfg_chk.redaction_state in _PRIVACY_ACTIVE_REDACTION_STATES:
                code = "REDACTION_IN_PROGRESS" if cfg_chk.redaction_state == "pending" else "REDACTION_FAILED"
                raise ConflictError(
                    f"知识库 '{vault_id}' 正在执行脱敏隔离或上次脱敏失败 ({cfg_chk.redaction_state})，禁止同步",
                    code=code,
                )
        scope = (changed_scope or "all").strip().lower() or "all"
        with self._job_lock:
            if trigger == "watcher":
                is_compiling = vault_id in self._active_compile_jobs
                last_compile = self._compile_finished_ts.get(vault_id)
                elapsed = (time.monotonic() - last_compile) if last_compile is not None else None
                in_cooldown = (elapsed is not None) and (elapsed < 8.0)

                if scope == "wiki" and (is_compiling or in_cooldown):
                    return {
                        "job_id": "",
                        "kind": "sync",
                        "vault_id": vault_id,
                        "status": "skipped",
                        "reason": "wiki_echo",
                    }
                if vault_id in self._active_sync_jobs:
                    self._pending_watcher_resync.add(vault_id)
                    return {
                        "job_id": self._active_sync_jobs[vault_id],
                        "kind": "sync",
                        "vault_id": vault_id,
                        "status": "queued_resync",
                        "reason": "sync_in_progress",
                    }
                if is_compiling:
                    self._pending_watcher_resync.add(vault_id)
                    return {
                        "job_id": self._active_compile_jobs[vault_id],
                        "kind": "sync",
                        "vault_id": vault_id,
                        "status": "queued_resync",
                        "reason": "compile_in_progress",
                    }
                if in_cooldown and not _bypass_cooldown:
                    assert elapsed is not None
                    self._pending_watcher_resync.add(vault_id)
                    remaining = max(0.0, 8.0 - elapsed)
                    self._schedule_resync_timer_locked(vault_id, remaining + 0.25)
                    return {
                        "job_id": "",
                        "kind": "sync",
                        "vault_id": vault_id,
                        "status": "queued_resync",
                        "reason": "compile_cooldown",
                    }
            else:
                existing_jid = self._active_sync_jobs.get(vault_id)
                if existing_jid and existing_jid in self._jobs and self._jobs[existing_jid].get("status") == "running":
                    return dict(self._jobs[existing_jid])

            job_id = f"job_{secrets.token_hex(5)}"
            job_rec: dict[str, Any] = {
                "job_id": job_id,
                "kind": "sync",
                "vault_id": vault_id,
                "trigger": trigger,
                "status": "running",
                "progress": {"phase": "starting", "done": 0, "total": 0, "current": ""},
                "started_at": _now_iso(),
                "finished_at": "",
                "result": None,
                "error": "",
                "error_category": "",
                "error_reason": "",
                "retryable": False,
                "dingtalk_status": "",
            }
            if len(self._jobs) > 100:
                oldest = list(self._jobs.keys())[:20]
                for k in oldest:
                    if self._jobs[k]["status"] != "running":
                        self._jobs.pop(k, None)
                        self._job_cancel_events.pop(k, None)
            self._jobs[job_id] = job_rec
            self._active_sync_jobs[vault_id] = job_id
            self._job_cancel_events[job_id] = threading.Event()

        def _on_sync_progress(prog: dict[str, Any]) -> None:
            if not isinstance(prog, dict):
                return
            with self._job_lock:
                cur = job_rec.get("progress")
                merged: dict[str, Any] = dict(cur) if isinstance(cur, dict) else {}
                for key in ("phase", "done", "total", "processed", "synced", "current"):
                    if key in prog:
                        merged[key] = prog[key]
                if "done" not in prog and "processed" in prog:
                    merged["done"] = prog["processed"]
                job_rec["progress"] = merged

        def _worker() -> None:
            try:
                self._sync_trigger_tls.trigger = trigger
                self._sync_trigger_tls.on_progress = _on_sync_progress
                try:
                    res = self.sync_registered_vault(vault_id, force=force)
                finally:
                    self._sync_trigger_tls.trigger = "manual"
                    self._sync_trigger_tls.on_progress = None
                dt_res = res.get("dingtalk_sync") if isinstance(res.get("dingtalk_sync"), dict) else None
                dt_st = str(dt_res.get("status") or "").upper() if dt_res is not None else ""
                if dt_res is None:
                    final_status = "done"
                    err_cat, err_reason, err_retryable, err_text = "", "", False, ""
                elif dt_st == "SUCCEEDED":
                    final_status = "done"
                    err_cat, err_reason, err_retryable, err_text = "", "", False, ""
                elif dt_st in {"PARTIAL_SAVED", "PARTIAL_STALE"}:
                    final_status = "partial"
                    err_cat, err_reason, err_retryable, err_text = _extract_dt_error_meta(dt_res)
                elif dt_st == "FAILED" or dt_res.get("aborted") or dt_res.get("ok") is False:
                    final_status = "failed"
                    err_cat, err_reason, err_retryable, err_text = _extract_dt_error_meta(dt_res)
                else:
                    final_status = "done"
                    err_cat, err_reason, err_retryable, err_text = "", "", False, ""

                rt = self._resolve_llm_runtime()
                cjob: dict[str, Any] | None = None
                allow_post_llm = (dt_res is None) or (dt_st in {"SUCCEEDED", "PARTIAL_SAVED"})
                if allow_post_llm and rt["ready"]:
                    try:
                        vpath_post = self.get_vault_path(vault_id)
                        cfg_post = VaultConfig.load(vpath_post)
                        if cfg_post.redaction_state in _PRIVACY_ACTIVE_REDACTION_STATES:
                            allow_post_llm = False
                        else:
                            assert_vault_llm_allowed(
                                cfg_post,
                                str(rt.get("base_url") or ""),
                                vault_id=vault_id,
                                config_dir=self.config_dir,
                            )
                    except PermissionError:
                        allow_post_llm = False
                    except Exception:
                        allow_post_llm = False

                if allow_post_llm and rt["ready"] and rt["auto_compile_on_sync"]:
                    should_compile = True
                    if trigger in {"watcher", "scheduler"}:
                        idx_res = res.get("index")
                        idx_rebuilt = (
                            isinstance(idx_res, dict)
                            and not bool(idx_res.get("noop"))
                            and not bool(idx_res.get("wiki_only_refresh"))
                        )
                        has_sync_changes = bool(
                            int(res.get("converted") or 0) > 0
                            or int(res.get("pruned") or 0) > 0
                            or int(res.get("purged_mirrors") or 0) > 0
                            or bool(res.get("rebuilt"))
                            or idx_rebuilt
                        )
                        if not has_sync_changes:
                            vpath = self.get_vault_path(vault_id)
                            cfg = VaultConfig.load(vpath)
                            eff_skip_csv, eff_rollup = self._effective_compile_flags(cfg, rt)
                            plan = plan_compilation(vpath, skip_csv=eff_skip_csv, project_rollup=eff_rollup)
                            should_compile = bool(
                                plan.get("uncompiled_sources") or plan.get("stale_pages")
                            )
                    if should_compile:
                        cjob = self.start_compile_job(vault_id, trigger=f"sync:{trigger}")
                        if cjob.get("job_id"):
                            res["compile_job"] = cjob
                if allow_post_llm and rt["ready"] and (not cjob or cjob.get("status") != "running"):
                    self.maybe_auto_generate_domain_profile_async(vault_id, reason=f"sync:{trigger}")
                with self._job_lock:
                    job_rec["status"] = final_status
                    job_rec["dingtalk_status"] = dt_st
                    job_rec["error"] = err_text
                    job_rec["error_category"] = err_cat
                    job_rec["error_reason"] = err_reason
                    job_rec["retryable"] = err_retryable
                    job_rec["result"] = res
                    job_rec["finished_at"] = _now_iso()
            except Exception as exc:
                err_cat = exc.category if isinstance(exc, DwsError) else str(getattr(exc, "category", "") or "")
                err_reason = exc.reason if isinstance(exc, DwsError) else str(getattr(exc, "reason", "") or "")
                err_retryable = (
                    bool(exc.retryable)
                    if isinstance(exc, DwsError)
                    else bool(getattr(exc, "retryable", err_cat != "auth"))
                )
                with self._job_lock:
                    job_rec["status"] = "failed"
                    job_rec["error"] = str(exc)
                    job_rec["error_category"] = err_cat
                    job_rec["error_reason"] = err_reason
                    job_rec["retryable"] = err_retryable
                    job_rec["finished_at"] = _now_iso()
            finally:
                should_resync = False
                with self._job_lock:
                    if self._active_sync_jobs.get(vault_id) == job_id:
                        self._active_sync_jobs.pop(vault_id, None)
                    self._job_cancel_events.pop(job_id, None)
                    self._job_threads.pop(job_id, None)
                    if (
                        not self._closed
                        and vault_id in self._pending_watcher_resync
                        and vault_id not in self._active_compile_jobs
                    ):
                        self._pending_watcher_resync.discard(vault_id)
                        should_resync = True
                if should_resync:
                    try:
                        self.start_sync_job(
                            vault_id,
                            force=False,
                            trigger="watcher",
                            changed_scope="source",
                            _bypass_cooldown=True,
                        )
                    except Exception:
                        pass

        sync_thread = threading.Thread(target=_worker, name=f"wctx-sync-{vault_id}", daemon=True)
        with self._job_lock:
            self._job_threads[job_id] = sync_thread
        sync_thread.start()
        return dict(job_rec)

    def get_job(self, job_id: str) -> dict[str, Any]:
        with self._job_lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                raise KeyError(f"Unknown job_id '{job_id}'")
            copy = dict(rec)
            if isinstance(copy.get("progress"), dict):
                copy["progress"] = dict(copy["progress"])
            return copy

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        with self._job_lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                raise KeyError(f"Unknown job_id '{job_id}'")
            ev = self._job_cancel_events.get(job_id)
            if ev is not None and rec.get("status") == "running":
                ev.set()
                prog = rec.get("progress")
                if isinstance(prog, dict):
                    prog["phase"] = "cancelling"
            return dict(rec)

    def set_vault_watch(self, vault_id: str, *, enabled: bool) -> dict[str, Any]:
        self.get_vault_path(vault_id)

        def _mut_watch(tx: _StateTx) -> tuple[list[str], dict[str, Any]]:
            watched = [str(x) for x in (tx.console.get("watched_vaults") or []) if str(x).strip()]
            if enabled and vault_id not in watched:
                watched.append(vault_id)
            elif not enabled:
                watched = [x for x in watched if x != vault_id]
            tx.console["watched_vaults"] = watched
            return watched, dict(tx.console)

        watched, snap_data = self._mutate_state(_mut_watch)
        self._refresh_watcher_targets(snap_data)
        return {"vault_id": vault_id, "watching": bool(enabled), "watched_vaults": watched}

    def get_vault_synonyms(self, vault_id: str) -> dict[str, Any]:
        vpath = self.get_vault_path(vault_id)
        cfg = VaultConfig.load(vpath)
        spath = cfg.synonyms_path
        groups: list[dict[str, Any]] = []
        if spath.is_file():
            try:
                raw = json.loads(spath.read_text(encoding="utf-8"))
                raw_groups = raw.get("groups") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
                for g in raw_groups or []:
                    if not isinstance(g, dict):
                        continue
                    can = [str(x).strip() for x in (g.get("canonical") or []) if str(x).strip()]
                    ali = [str(x).strip() for x in (g.get("aliases") or []) if str(x).strip()]
                    if can or ali:
                        groups.append({"canonical": can, "aliases": ali})
            except (OSError, ValueError):
                groups = []
        return {"vault_id": vault_id, "path": str(spath), "groups": groups}

    def save_vault_synonyms(self, vault_id: str, groups: list[dict[str, Any]]) -> dict[str, Any]:
        vpath = self.get_vault_path(vault_id)
        cfg = VaultConfig.load(vpath)
        cleaned: list[dict[str, list[str]]] = []
        for g in groups or []:
            if not isinstance(g, dict):
                continue
            can = [str(x).strip() for x in (g.get("canonical") or []) if str(x).strip()]
            ali = [str(x).strip() for x in (g.get("aliases") or []) if str(x).strip()]
            if can and ali:
                cleaned.append({"canonical": can, "aliases": ali})
        payload = {"version": 1, "groups": cleaned}
        _atomic_write_json(cfg.synonyms_path, payload)
        # Ensure active service reloads synonyms immediately
        svc = self.gateway.services.get(vault_id)
        if svc is not None:
            svc.context_engine.synonym_book = SynonymBook(cfg.synonyms_path)
        return {"vault_id": vault_id, "path": str(cfg.synonyms_path), "groups": cleaned, "count": len(cleaned)}

    def _resolve_playground_principal(self, principal_spec: dict[str, Any] | None = None) -> tuple[Principal, str]:
        target_principal = Principal(uid="playground-admin", groups=("admin",), allowed_vaults=("*",))
        spec = principal_spec or {}
        spec_kind = str(spec.get("type") or "admin").strip()
        if spec_kind == "token" and spec.get("token_id"):
            tok = next((t for t in self.list_tokens_public() if t["id"] == spec["token_id"]), None)
            if tok is None:
                raise ValueError(f"未找到令牌 '{spec['token_id']}'")
            target_principal = Principal(
                uid=tok["uid"],
                groups=tuple(tok["groups"]),
                allowed_vaults=tuple(tok["allowed_vaults"]),
            )
        elif spec_kind == "group":
            grps = tuple(str(g).strip() for g in (spec.get("groups") or []) if str(g).strip()) or ("reader",)
            group_cfg = self.get_group_vaults()
            primary_grp = grps[0]
            group_vaults = tuple(group_cfg[primary_grp]) if primary_grp in group_cfg else ("*",)
            target_principal = Principal(uid="playground-role", groups=grps, allowed_vaults=group_vaults)
        return target_principal, spec_kind

    def is_assistant_disabled(self) -> bool:
        with self._lock:
            data = self._load_console_data()
        cfg = data.get("assistant")
        return bool(isinstance(cfg, dict) and cfg.get("disabled") is True)

    def get_assistant_config(self, *, skip_remote_probe: bool = False) -> dict[str, Any]:
        rt = self._resolve_assistant_llm_runtime()
        cur_base = str(rt.get("base_url") or "").strip().rstrip("/")
        cur_model = str(rt.get("model") or "").strip()
        cur_local = is_local_llm_url(cur_base) if cur_base else False
        llm_ready = bool(rt.get("ready"))

        with self._lock:
            data = self._load_console_data()
            rem_doc = self._load_remotes_doc()
        asst = data.get("assistant") if isinstance(data.get("assistant"), dict) else {}
        enabled_vaults = asst.get("enabled_vaults") if isinstance(asst.get("enabled_vaults"), dict) else {}
        conf_map = (
            asst.get("remote_undeclared_confirmations")
            if isinstance(asst.get("remote_undeclared_confirmations"), dict)
            else {}
        )
        creds = rem_doc.get("credentials") if isinstance(rem_doc.get("credentials"), dict) else {}

        # Live lightweight /v1/vaults preflight per unique remote (gateway_url, token)
        remote_pairs: dict[tuple[str, str], None] = {}
        if not skip_remote_probe:
            for item in data.get("vaults") or []:
                if not isinstance(item, dict) or item.get("kind") != "remote":
                    continue
                if bool(item.get("disconnected")):
                    continue
                vid = str(item.get("id") or "").strip()
                gw = str(item.get("gateway_url") or "").strip().rstrip("/")
                tok = str((creds.get(vid) or {}).get("token") or "").strip()
                if gw and tok:
                    remote_pairs.setdefault((gw, tok), None)

        live_remote_cache: dict[tuple[str, str], tuple[dict[str, dict[str, Any]] | None, str]] = {}
        if remote_pairs:
            def _probe_one(pair: tuple[str, str]) -> tuple[tuple[str, str], dict[str, dict[str, Any]] | None, str]:
                gw_u, tok_u = pair
                try:
                    return pair, _fetch_remote_vaults_cancellable(gw_u, tok_u, cancel_token=CancelToken(), timeout=2.0), ""
                except Exception as exc:
                    return pair, None, str(exc)

            with ThreadPoolExecutor(max_workers=min(4, len(remote_pairs))) as pool:
                for pair, vmap, err_s in pool.map(_probe_one, list(remote_pairs.keys())):
                    live_remote_cache[pair] = (vmap, err_s)

        stale_confirm_ids: list[str] = []
        vaults_out: dict[str, dict[str, Any]] = {}

        for item in data.get("vaults") or []:
            if not isinstance(item, dict):
                continue
            vid = str(item.get("id") or "").strip()
            if not vid:
                continue

            auth_rec = enabled_vaults.get(vid) if isinstance(enabled_vaults.get(vid), dict) else None
            auth_base = str((auth_rec or {}).get("base_url") or "").strip().rstrip("/")
            auth_model = str((auth_rec or {}).get("model") or "").strip()
            raw_enabled = auth_rec is not None
            # Decoupled from (base_url, model): non-sensitive & remote allow vaults stay authorized across model switches.
            needs_reconfirm = False

            if item.get("kind") != "remote":
                raw_p = str(item.get("path") or "").strip()
                sensitive = False
                local_egress = "allow"
                vname = vid
                dp_local: dict[str, Any] = {}
                if raw_p:
                    try:
                        cfg = VaultConfig.load(Path(raw_p).expanduser().resolve())
                        sensitive = is_private_vault(cfg, vault_id=vid, config_dir=self.config_dir)
                        local_egress = resolve_vault_llm_egress(cfg.llm_egress, vault_sensitive=bool(cfg.sensitive))
                        if sensitive and local_egress == "allow":
                            local_egress = "only_local"
                        vname = cfg.name or vid
                        dp_local = dict(cfg.domain_profile or {})
                    except Exception:
                        sensitive = False
                        local_egress = "forbid"
                blocked_reason = ""
                if local_egress == "forbid":
                    blocked_reason = "该知识库策略禁止大模型访问 (forbid)"
                elif (sensitive or local_egress == "only_local") and cur_base and not cur_local:
                    blocked_reason = "敏感/仅本机库仅允许本机回环地址的模型（127.0.0.1 / localhost）"
                elif (sensitive or local_egress == "only_local") and not cur_base:
                    blocked_reason = "敏感/仅本机库需配置本机回环地址模型后方可启用"
                local_auth = bool(raw_enabled and not blocked_reason and llm_ready)
                vaults_out[vid] = {
                    "kind": "local",
                    "name": vname,
                    "enabled": raw_enabled,
                    "authorized": local_auth,
                    "needs_reconfirm": needs_reconfirm,
                    "sensitive": sensitive,
                    "vault_llm_egress": local_egress,
                    "llm_egress": local_egress,
                    "domain_profile": dp_local,
                    "manual_description": "",
                    "supports_search": True,
                    "undeclared_confirmed": True,
                    "needs_undeclared_confirm": False,
                    "online": True,
                    "online_error": "",
                    "probe_pending": False,
                    "boot_eligible": local_auth,
                    "blocked_reason": blocked_reason,
                    "authorized_base_url": auth_base,
                    "authorized_model": auth_model,
                }
                continue

            gw = str(item.get("gateway_url") or "").strip().rstrip("/")
            rvid = str(item.get("remote_vault_id") or vid).strip()
            tok = str((creds.get(vid) or {}).get("token") or "").strip()
            manual_desc = str(item.get("manual_description") or "")
            if bool(item.get("disconnected")):
                is_sens = bool(item.get("cached_sensitive") is True)
                eff_egress = resolve_effective_llm_egress(
                    str(item.get("cached_llm_egress") or ""),
                    vault_sensitive=is_sens,
                )
                dp_rem = dict(item.get("cached_domain_profile") or {}) if isinstance(item.get("cached_domain_profile"), dict) else {}
                vname = str(item.get("name") or rvid)
                vaults_out[vid] = {
                    "kind": "remote",
                    "name": vname,
                    "enabled": False,
                    "authorized": False,
                    "needs_reconfirm": False,
                    "sensitive": is_sens,
                    "llm_egress": eff_egress,
                    "domain_profile": dp_rem,
                    "manual_description": manual_desc,
                    "supports_search": False,
                    "undeclared_confirmed": eff_egress != "undeclared",
                    "needs_undeclared_confirm": False,
                    "online": False,
                    "online_error": "",
                    "probe_pending": False,
                    "disconnected": True,
                    "access_revoked": False,
                    "boot_eligible": False,
                    "blocked_reason": "远程知识库已手动断开，请前往「设备与客户端」或知识库详情一键重连",
                    "authorized_base_url": auth_base,
                    "authorized_model": auth_model,
                }
                continue
            is_access_revoked = bool(item.get("access_revoked"))
            revoked_reason = str(item.get("access_revoked_reason") or "").strip() or f"服务端已收回知识库 '{rvid}' 的访问权限"
            online: bool | None = False
            online_err = ""
            probe_pending = False
            matched_rv: dict[str, Any] | None = None
            if not gw or not tok:
                online = False
                online_err = "缺少远端网关地址或访问令牌"
            elif skip_remote_probe:
                if is_access_revoked:
                    online = False
                    probe_pending = False
                    online_err = revoked_reason
                else:
                    online = None
                    probe_pending = True
                    online_err = ""
            else:
                vmap, probe_err = live_remote_cache.get((gw, tok), (None, "未检测远端网关"))
                if vmap is not None:
                    matched_rv = vmap.get(rvid)
                    if matched_rv is not None:
                        online = True
                    else:
                        online_err = revoked_reason if is_access_revoked else f"远端网关未授权或不存在知识库 '{rvid}'"
                else:
                    online_err = revoked_reason if is_access_revoked else probe_err

            if is_access_revoked and (skip_remote_probe or matched_rv is None):
                is_sens = bool(item.get("cached_sensitive") is True)
                eff_egress = resolve_effective_llm_egress(
                    str(item.get("cached_llm_egress") or ""),
                    vault_sensitive=is_sens,
                )
                dp_rem = dict(item.get("cached_domain_profile") or {}) if isinstance(item.get("cached_domain_profile"), dict) else {}
                vname = str(item.get("name") or rvid)
                vaults_out[vid] = {
                    "kind": "remote",
                    "name": vname,
                    "enabled": False,
                    "authorized": False,
                    "needs_reconfirm": False,
                    "sensitive": is_sens,
                    "llm_egress": eff_egress,
                    "domain_profile": dp_rem,
                    "manual_description": manual_desc,
                    "supports_search": False,
                    "undeclared_confirmed": eff_egress != "undeclared",
                    "needs_undeclared_confirm": False,
                    "online": False,
                    "online_error": revoked_reason,
                    "probe_pending": False,
                    "disconnected": False,
                    "access_revoked": True,
                    "boot_eligible": False,
                    "blocked_reason": revoked_reason,
                    "authorized_base_url": auth_base,
                    "authorized_model": auth_model,
                }
                continue

            if matched_rv is not None:
                is_sens = bool(matched_rv.get("sensitive") is True)
                eff_egress = resolve_effective_llm_egress(
                    str(matched_rv.get("llm_egress") or ""),
                    vault_sensitive=is_sens,
                )
                dp_rem = dict(matched_rv.get("domain_profile") or {})
                vname = str(matched_rv.get("name") or item.get("name") or rvid)
                supports_search = bool(matched_rv.get("supports_search") is True)
                supports_visual = bool(matched_rv.get("supports_visual") is True)
                if eff_egress in {"only_local", "forbid", "allow"} and vid in conf_map:
                    stale_confirm_ids.append(vid)
            else:
                is_sens = bool(item.get("cached_sensitive") is True)
                eff_egress = resolve_effective_llm_egress(
                    str(item.get("cached_llm_egress") or ""),
                    vault_sensitive=is_sens,
                )
                dp_rem = dict(item.get("cached_domain_profile") or {}) if isinstance(item.get("cached_domain_profile"), dict) else {}
                vname = str(item.get("name") or rvid)
                supports_search = bool(item.get("cached_supports_search") is True) if probe_pending else False
                supports_visual = bool(item.get("cached_supports_visual") is True) if probe_pending else False

            confirmed = eff_egress != "undeclared" or (
                vid not in stale_confirm_ids
                and bool(cur_base and cur_model)
                and _is_undeclared_confirmed(
                    conf_map,
                    vid,
                    gateway_url=gw,
                    remote_vault_id=rvid,
                    base_url=cur_base,
                    model=cur_model,
                )
            )
            eff_vis_target = _resolve_effective_visual_target_url(rt)
            remote_visual_allowed = bool(
                supports_visual
                and eff_egress != "forbid"
                and confirmed
                and (
                    (not is_sens and eff_egress not in RESTRICTED_EGRESS)
                    or (bool(eff_vis_target) and is_local_llm_url(eff_vis_target))
                )
            )
            blocked_reason = ""
            if eff_egress == "forbid":
                blocked_reason = "远端提供方已禁止大模型访问 (forbid)"
            elif is_sens or eff_egress == "only_local":
                if cur_base and not cur_local:
                    blocked_reason = "该远端库策略仅允许本机回环地址的模型（127.0.0.1 / localhost）"
                elif not cur_base:
                    blocked_reason = "该远端库需配置本机回环地址模型后方可启用"
            elif eff_egress == "undeclared" and not confirmed:
                blocked_reason = "该远端库未声明云端大模型访问策略 (undeclared)，开启前需确认数据访问风险"
            elif online is False:
                blocked_reason = online_err

            boot_eligible = bool(raw_enabled and confirmed and not blocked_reason and llm_ready and gw and tok)
            vaults_out[vid] = {
                "kind": "remote",
                "name": vname,
                "enabled": raw_enabled,
                "authorized": bool((online is True) and raw_enabled and confirmed and not blocked_reason and llm_ready),
                "needs_reconfirm": needs_reconfirm,
                "sensitive": is_sens,
                "llm_egress": eff_egress,
                "domain_profile": dp_rem,
                "manual_description": manual_desc,
                "supports_search": supports_search,
                "supports_visual": supports_visual,
                "remote_visual_allowed": remote_visual_allowed,
                "undeclared_confirmed": confirmed,
                "needs_undeclared_confirm": bool(eff_egress == "undeclared" and not confirmed),
                "online": online,
                "online_error": online_err,
                "probe_pending": probe_pending,
                "disconnected": False,
                "access_revoked": False,
                "boot_eligible": boot_eligible,
                "blocked_reason": blocked_reason,
                "authorized_base_url": auth_base,
                "authorized_model": auth_model,
            }

        if stale_confirm_ids and not skip_remote_probe:
            def _prune_stale(tx: _StateTx) -> None:
                asst_c = tx.console.get("assistant")
                if not isinstance(asst_c, dict):
                    tx.save_console = False
                    return
                cm = asst_c.get("remote_undeclared_confirmations")
                if not isinstance(cm, dict):
                    tx.save_console = False
                    return
                changed = False
                for sid in stale_confirm_ids:
                    if sid in cm:
                        cm.pop(sid, None)
                        changed = True
                tx.save_console = changed

            self._mutate_state(_prune_stale)

        eff_vlm_base = _resolve_effective_visual_target_url(rt)
        raw_visual_ready = bool((rt.get("supports_vision") and llm_ready) or rt.get("vlm_ready"))
        has_sensitive_enabled = any(
            (v.get("enabled") or v.get("authorized"))
            and (bool(v.get("sensitive")) or str(v.get("llm_egress") or "").strip().lower() in RESTRICTED_EGRESS)
            for v in vaults_out.values()
        )
        visual_ready_for_session = bool(
            raw_visual_ready and (not has_sensitive_enabled or (eff_vlm_base and is_local_llm_url(eff_vlm_base)))
        )

        return {
            "enabled": True,
            "llm_ready": llm_ready,
            "llm_mode": str(rt.get("llm_mode") or "inherit"),
            "provider": str(rt.get("provider") or ""),
            "protocol": str(rt.get("protocol") or "openai"),
            "base_url": cur_base,
            "model": cur_model,
            "max_tokens": int(rt.get("max_tokens") or 4096),
            "disable_thinking": bool(rt.get("disable_thinking", False)),
            "has_api_key": bool(rt.get("has_api_key")),
            "has_dedicated_api_key": bool(rt.get("has_dedicated_api_key")),
            "api_key_masked": str(rt.get("api_key_masked") or ""),
            "key_source": str(rt.get("key_source") or "none"),
            "key_optional": bool(rt.get("key_optional")),
            "is_local_llm": cur_local,
            "supports_vision": bool(rt.get("supports_vision", False)),
            "vlm_mode": str(rt.get("vlm_mode") or "inherit_compiler"),
            "vlm_ready": bool(rt.get("vlm_ready", False)),
            "visual_ready_for_session": visual_ready_for_session,
            "vlm_protocol": str(rt.get("vlm_protocol") or "openai"),
            "vlm_base_url": str(rt.get("vlm_base_url") or ""),
            "vlm_model": str(rt.get("vlm_model") or ""),
            "effective_vlm_base_url": eff_vlm_base,
            "has_vlm_api_key": bool(rt.get("has_vlm_api_key", False)),
            "vlm_api_key_masked": str(rt.get("vlm_api_key_masked") or ""),
            "vlm_key_optional": bool(rt.get("vlm_key_optional", False)),
            "tool_support_degraded": self._tool_support_cache.is_unsupported(cur_base, cur_model),
            "remote_probe_skipped": bool(skip_remote_probe),
            "vaults": vaults_out,
        }

    def set_remote_manual_description(self, vault_id: str, description: str) -> dict[str, Any]:
        vid = (vault_id or "").strip()
        if not vid:
            raise ValueError("缺少知识库 ID")
        rec = self.get_vault_record(vid)
        if rec.get("kind") != "remote":
            raise ValueError("仅远端挂载库支持手动补充领域描述")
        desc = str(description or "").strip()[:200]

        def _mut_desc(tx: _StateTx) -> None:
            for item in tx.console.get("vaults") or []:
                if isinstance(item, dict) and str(item.get("id") or "") == vid and item.get("kind") == "remote":
                    if desc:
                        item["manual_description"] = desc
                    else:
                        item.pop("manual_description", None)
                    return
            raise KeyError(f"未找到远端知识库 '{vid}'")

        self._mutate_state(_mut_desc)
        return {"vault_id": vid, "manual_description": desc}

    def set_remote_undeclared_confirm(
        self,
        vault_id: str,
        confirmed: bool,
        *,
        also_enable: bool = False,
    ) -> dict[str, Any]:
        vid = (vault_id or "").strip()
        if not vid:
            raise ValueError("缺少知识库 ID")
        rec = self.get_vault_record(vid)
        if rec.get("kind") != "remote":
            raise ValueError("仅远端挂载库支持未声明云端大模型访问策略确认")

        if not confirmed:
            def _mut_unconfirm(tx: _StateTx) -> None:
                asst = tx.console.get("assistant")
                if not isinstance(asst, dict):
                    tx.save_console = False
                    return
                changed = False
                confs = asst.get("remote_undeclared_confirmations")
                if isinstance(confs, dict) and vid in confs:
                    confs.pop(vid, None)
                    changed = True
                ev = asst.get("enabled_vaults")
                if isinstance(ev, dict) and vid in ev:
                    ev.pop(vid, None)
                    changed = True
                tx.save_console = changed

            self._mutate_state(_mut_unconfirm)
            return self.get_assistant_config()

        rt = self._resolve_assistant_llm_runtime()
        cur_base = str(rt.get("base_url") or "").strip().rstrip("/")
        cur_model = str(rt.get("model") or "").strip()
        if not rt.get("ready") or not cur_base or not cur_model:
            raise ValueError("尚未配置可用的大模型，请先在设置中完成模型配置")

        gw = str(rec.get("gateway_url") or "").strip().rstrip("/")
        rvid = str(rec.get("remote_vault_id") or vid).strip()
        tok = self.get_remote_token(vid)
        vmap = _fetch_remote_vaults_cancellable(gw, tok, cancel_token=CancelToken(), timeout=4.0)
        matched = vmap.get(rvid)
        if matched is None:
            raise PermissionError(f"远端网关未授权或不存在知识库 '{rvid}'")

        is_sens = bool(matched.get("sensitive") is True)
        eff_egress = resolve_effective_llm_egress(str(matched.get("llm_egress") or ""), vault_sensitive=is_sens)
        if is_sens:
            raise PermissionError("该远端库标记为敏感库，受安全铁律保护，禁止通过安全确认放行非回环模型")
        if eff_egress == "forbid":
            raise PermissionError("远端提供方已禁止大模型访问 (forbid)，无法确认启用")
        if eff_egress == "only_local":
            raise PermissionError("远端提供方已声明仅允许本机模型 (only_local)，无法通过未声明确认放行")

        def _mut_confirm(tx: _StateTx) -> None:
            asst = dict(tx.console.get("assistant")) if isinstance(tx.console.get("assistant"), dict) else {}
            confs = (
                dict(asst.get("remote_undeclared_confirmations"))
                if isinstance(asst.get("remote_undeclared_confirmations"), dict)
                else {}
            )
            confs[vid] = {
                "gateway_url": gw,
                "remote_vault_id": rvid,
                "base_url": cur_base,
                "model": cur_model,
                "confirmed_at": _now_iso(),
            }
            asst["remote_undeclared_confirmations"] = confs
            if also_enable:
                ev = dict(asst.get("enabled_vaults")) if isinstance(asst.get("enabled_vaults"), dict) else {}
                ev[vid] = {
                    "base_url": cur_base,
                    "model": cur_model,
                    "enabled_at": _now_iso(),
                }
                asst["enabled_vaults"] = ev
            asst.setdefault("disabled", False)
            tx.console["assistant"] = asst

        self._mutate_state(_mut_confirm)
        return self.get_assistant_config()

    def set_assistant_vault_enabled(self, vault_id: str, enabled: bool) -> dict[str, Any]:
        vid = (vault_id or "").strip()
        if not vid:
            raise ValueError("缺少知识库 ID")
        rec = self.get_vault_record(vid)
        is_remote = rec.get("kind") == "remote"

        if not enabled:
            def _mut_disable(tx: _StateTx) -> None:
                asst = dict(tx.console.get("assistant")) if isinstance(tx.console.get("assistant"), dict) else {}
                ev = dict(asst.get("enabled_vaults")) if isinstance(asst.get("enabled_vaults"), dict) else {}
                if vid in ev:
                    ev.pop(vid, None)
                    asst["enabled_vaults"] = ev
                    tx.console["assistant"] = asst
                else:
                    tx.save_console = False

            self._mutate_state(_mut_disable)
            return self.get_assistant_config()

        rt = self._resolve_assistant_llm_runtime()
        cur_base = str(rt.get("base_url") or "").strip().rstrip("/")
        cur_model = str(rt.get("model") or "").strip()
        if not rt.get("ready") or not cur_base or not cur_model:
            raise ValueError("尚未配置可用的大模型，请先在设置中完成模型配置")

        if not is_remote:
            vpath = self.get_vault_path(vid)
            cfg = VaultConfig.load(vpath)
            assert_vault_llm_allowed(cfg, cur_base, vault_id=vid, config_dir=self.config_dir)
        else:
            gw = str(rec.get("gateway_url") or "").strip().rstrip("/")
            rvid = str(rec.get("remote_vault_id") or vid).strip()
            tok = self.get_remote_token(vid)
            vmap = _fetch_remote_vaults_cancellable(gw, tok, cancel_token=CancelToken(), timeout=4.0)
            matched = vmap.get(rvid)
            if matched is None:
                raise PermissionError(f"远端网关未授权或不存在知识库 '{rvid}'")
            is_sens = bool(matched.get("sensitive") is True)
            eff_egress = resolve_effective_llm_egress(str(matched.get("llm_egress") or ""), vault_sensitive=is_sens)
            if eff_egress != "undeclared":
                def _prune_remote_conf(tx: _StateTx) -> None:
                    asst = tx.console.get("assistant")
                    cm = asst.get("remote_undeclared_confirmations") if isinstance(asst, dict) else None
                    if isinstance(cm, dict) and vid in cm:
                        cm.pop(vid, None)
                    else:
                        tx.save_console = False

                self._mutate_state(_prune_remote_conf)
            if eff_egress == "forbid":
                raise PermissionError("远端提供方已禁止大模型访问 (forbid)")
            if (is_sens or eff_egress == "only_local") and not is_local_llm_url(cur_base):
                raise PermissionError("该远端库策略仅允许本机回环地址的模型（127.0.0.1 / localhost）")
            if eff_egress == "undeclared":
                with self._lock:
                    data = self._load_console_data()
                asst = data.get("assistant") if isinstance(data.get("assistant"), dict) else {}
                confs = (
                    asst.get("remote_undeclared_confirmations")
                    if isinstance(asst.get("remote_undeclared_confirmations"), dict)
                    else {}
                )
                if not _is_undeclared_confirmed(
                    confs,
                    vid,
                    gateway_url=gw,
                    remote_vault_id=rvid,
                    base_url=cur_base,
                    model=cur_model,
                ):
                    raise PermissionError("该远端库未声明云端大模型访问策略 (undeclared)，请先完成安全确认")

        def _mut_enable(tx: _StateTx) -> None:
            asst = dict(tx.console.get("assistant")) if isinstance(tx.console.get("assistant"), dict) else {}
            ev = dict(asst.get("enabled_vaults")) if isinstance(asst.get("enabled_vaults"), dict) else {}
            ev[vid] = {
                "base_url": cur_base,
                "model": cur_model,
                "enabled_at": _now_iso(),
            }
            asst["enabled_vaults"] = ev
            asst.setdefault("disabled", False)
            tx.console["assistant"] = asst

        self._mutate_state(_mut_enable)
        return self.get_assistant_config()

    def _resolve_assistant_local_file(
        self,
        *,
        vault_id: str,
        source: str,
        require_llm_ready: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        vid = (vault_id or "").strip()
        src = str(source or "").strip().replace("\\", "/")
        if not vid or not src or ".." in src.split("/"):
            return 400, {"status": "invalid", "error": "缺少或非法的知识库 ID 或文档路径"}
        if src.startswith("补充/"):
            return 400, {"status": "invalid", "error": "记忆条目不包含磁盘原文件"}

        try:
            rec = self.get_vault_record(vid)
        except KeyError:
            return 404, {"status": "not_found", "error": f"未找到知识库 '{vid}'"}
        if rec.get("kind") == "remote":
            return 400, {"status": "invalid", "error": "暂不支持直接读取或打开远端库的原文件"}

        with self._lock:
            data = self._load_console_data()
        asst = data.get("assistant") if isinstance(data.get("assistant"), dict) else {}
        if not asst.get("enabled", True):
            return 403, {"status": "unauthorized", "error": "内置问答助手已被禁用"}
        ev = asst.get("enabled_vaults") if isinstance(asst.get("enabled_vaults"), dict) else {}
        if not isinstance(ev.get(vid), dict):
            return 403, {"status": "unauthorized", "error": f"知识库 '{vid}' 尚未开启内置问答"}

        rt = self._resolve_assistant_llm_runtime()
        cur_base = str(rt.get("base_url") or "").strip().rstrip("/")
        cur_model = str(rt.get("model") or "").strip()
        cur_local = is_local_llm_url(cur_base) if cur_base else False
        if require_llm_ready and (not rt.get("ready") or not cur_base or not cur_model):
            return 403, {"status": "unauthorized", "error": "尚未配置可用的大模型"}

        vpath = self.get_vault_path(vid)
        cfg = VaultConfig.load(vpath)
        try:
            assert_vault_llm_allowed(cfg, cur_base, vault_id=vid, config_dir=self.config_dir)
        except PermissionError as exc:
            return 403, {"status": "blocked", "error": str(exc)}

        svc = self.gateway.services.get(vid) or self.gateway.upsert_vault(vid, vpath)
        admin = Principal(uid="console-admin", groups=("admin",))
        snap = svc._get_snapshot()

        if _is_catalog_ref(src, cfg):
            cpath = cfg.catalog_path
            if cpath.is_symlink():
                return 403, {"status": "blocked", "error": "禁止访问符号链接文件"}
            resolved = cpath.resolve()
            vroot = cfg.root.resolve()
            if (vroot not in resolved.parents and resolved.parent != vroot) or not resolved.is_file():
                return 404, {"status": "not_found", "error": f"未找到目录文件 '{src}'"}
            return 200, {
                "path": resolved,
                "cfg": cfg,
                "svc": svc,
                "snap": snap,
                "norm_source": cfg.catalog_file,
                "kind": _classify_source_file_kind(resolved),
                "is_wiki": False,
                "origin_sources": [],
                "mirror_path": None,
            }

        if cfg.is_wiki_ref(src):
            for pfx in (cfg.wiki_prefix, "wiki/", "知识库/"):
                if src.startswith(pfx):
                    w_rel = src[len(pfx):].strip()
                    break
            else:
                w_rel = src
            parts = w_rel.split("/")
            if (
                not w_rel
                or "\\" in w_rel
                or w_rel.startswith("/")
                or not w_rel.endswith(".md")
                or any(not seg or seg in {".", ".."} or seg.startswith(".") for seg in parts)
            ):
                return 400, {"status": "invalid", "error": "非法的知识页路径"}
            w_root = cfg.wiki_root.resolve()
            unres_w = w_root / w_rel
            if unres_w.is_symlink():
                return 403, {"status": "blocked", "error": "禁止访问符号链接文件"}
            wpath = unres_w.resolve()
            if w_root not in wpath.parents or not wpath.is_file():
                return 404, {"status": "not_found", "error": f"未找到知识页 '{src}'"}
            w_norm = f"{cfg.wiki_prefix}{w_rel}"
            w_refs = snap.index.get_wiki_sources(w_norm)
            if not svc.policy.can_access_wiki(admin, w_norm, w_refs):
                return 403, {"status": "blocked", "error": f"无权访问知识页 '{w_norm}'"}
            allowed_refs = [
                str(r).strip()
                for r in w_refs
                if isinstance(r, str) and str(r).strip() and svc.policy.can_access_source(admin, r)
            ][:12]
            return 200, {
                "path": wpath,
                "cfg": cfg,
                "svc": svc,
                "snap": snap,
                "norm_source": w_norm,
                "kind": _classify_source_file_kind(wpath),
                "is_wiki": True,
                "origin_sources": allowed_refs,
                "mirror_path": None,
            }

        if not cfg.is_source_ref(src):
            return 400, {"status": "invalid", "error": f"非法的资料路径 '{src}'"}

        norm_src = cfg.normalize_source_ref(src)
        if is_excluded_source(norm_src, svc.exclude_patterns):
            return 403, {"status": "blocked", "error": f"该资料已被知识库排除策略屏蔽 '{norm_src}'"}
        if not svc.policy.can_access_source(admin, norm_src):
            return 403, {"status": "blocked", "error": f"无权访问资料 '{norm_src}'"}

        resolved_pair = cfg.resolve_source_file(norm_src)
        if resolved_pair is None:
            return 403, {"status": "blocked", "error": f"路径越界或包含符号链接 '{norm_src}'"}
        fpath, _jail = resolved_pair
        if not fpath.is_file():
            return 404, {"status": "not_found", "error": f"原资料文件不存在 '{norm_src}'"}

        rel_s = cfg.strip_source_prefix(norm_src)
        mpath = svc._resolve_mirror_jailed(snap, norm_src, rel_s)
        return 200, {
            "path": fpath,
            "cfg": cfg,
            "svc": svc,
            "snap": snap,
            "norm_source": norm_src,
            "kind": _classify_source_file_kind(fpath),
            "is_wiki": False,
            "origin_sources": [],
            "mirror_path": mpath,
        }

    def _read_local_full_citation_text(
        self,
        *,
        svc: Any,
        cfg: VaultConfig,
        snap: Any,
        src: str,
        start_line: int | None,
        end_line: int | None,
    ) -> dict[str, Any] | None:
        target_path: Path | None = None
        norm_src = src
        if _is_catalog_ref(src, cfg):
            cpath = cfg.catalog_path.resolve()
            if (cfg.root.resolve() in cpath.parents or cpath.parent == cfg.root.resolve()) and cpath.is_file():
                target_path = cpath
                norm_src = cfg.catalog_file
        elif cfg.is_wiki_ref(src):
            for pfx in (cfg.wiki_prefix, "wiki/", "知识库/"):
                if src.startswith(pfx):
                    w_rel = src[len(pfx):].strip()
                    break
            else:
                w_rel = src
            w_root = cfg.wiki_root.resolve()
            wpath = (w_root / w_rel).resolve()
            if w_root in wpath.parents and wpath.is_file():
                target_path = wpath
                norm_src = f"{cfg.wiki_prefix}{w_rel}"
        elif cfg.is_source_ref(src):
            norm_src = cfg.normalize_source_ref(src)
            rel_s = cfg.strip_source_prefix(norm_src)
            target_path = svc._resolve_mirror_jailed(snap, norm_src, rel_s)

        if target_path is None or not target_path.is_file():
            return None

        try:
            read_cap = cfg.max_doc_bytes
            if cfg.is_source_ref(src):
                m_rel_preview = target_path.relative_to(cfg.mirrors_root.resolve()).as_posix()
                m_entry_preview = snap.docs_by_source.get(norm_src) if hasattr(snap, "docs_by_source") else None
                read_cap = effective_mirror_max_bytes(cfg, m_rel_preview, manifest_entry=m_entry_preview)
            all_lines = svc._read_all_lines_no_symlink(target_path, read_cap)
        except (OSError, ValueError):
            return None

        total_lines = len(all_lines)
        if total_lines == 0:
            return {
                "source": norm_src,
                "start": 1,
                "end": 0,
                "total_lines": 0,
                "text": "",
                "truncated": False,
            }

        req_s = max(1, min(int(start_line or 1), total_lines))
        req_e = max(req_s, min(int(end_line or req_s), total_lines))

        full_text = "\n".join(all_lines)
        if total_lines <= _FULL_READ_MAX_LINES and len(full_text.encode("utf-8", errors="replace")) <= _FULL_READ_MAX_BYTES:
            return {
                "source": norm_src,
                "start": 1,
                "end": total_lines,
                "total_lines": total_lines,
                "text": full_text,
                "truncated": False,
            }

        win_s = max(1, req_s - 150)
        win_e = min(total_lines, req_e + 250)
        picked = all_lines[win_s - 1:win_e]
        kept: list[str] = []
        used = 0
        for idx, ln in enumerate(picked):
            b_len = len(ln.encode("utf-8", errors="replace")) + (1 if idx > 0 else 0)
            if used + b_len > _WINDOW_READ_MAX_BYTES and kept:
                break
            kept.append(ln)
            used += b_len
        actual_e = win_s + len(kept) - 1
        return {
            "source": norm_src,
            "start": win_s,
            "end": actual_e,
            "total_lines": total_lines,
            "text": "\n".join(kept),
            "truncated": win_s > 1 or actual_e < total_lines,
        }

    @staticmethod
    def _format_citation_read_result(
        raw: dict[str, Any],
        *,
        vault_id: str,
        source: str,
        mode: str,
        start_line: int | None,
        end_line: int | None = None,
        page_num: int | None,
        errata_pins: list[dict[str, str]] | None = None,
        extra_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        meta = dict(extra_meta or {})
        if mode == "outline":
            secs, outline_txt, trunc = truncate_read_outline(
                raw.get("sections") if isinstance(raw.get("sections"), list) else [],
                str(raw.get("text") or ""),
            )
            out = {
                "status": "ok",
                "vault_id": vault_id,
                "source": source,
                "mode": "outline",
                "sections": secs,
                "content": outline_txt,
                "text": outline_txt,
                "truncated": bool(trunc),
            }
            out.update(meta)
            return out
        raw_text = str(raw.get("text") or "")
        if page_num is not None or raw.get("page_num") is not None:
            eff_page = int(raw.get("page_num") if raw.get("page_num") is not None else page_num)
            clipped = raw_text[:KB_READ_LINES_MAX_CHARS]
            out = {
                "status": "ok",
                "vault_id": vault_id,
                "source": source,
                "mode": "lines",
                "page_num": eff_page,
                "content": clipped,
                "text": clipped,
                "truncated": len(raw_text) > KB_READ_LINES_MAX_CHARS,
                "errata_pins": list(errata_pins or []),
            }
            out.update(meta)
            return out
        if raw.get("_full_document"):
            req_start = int(raw.get("start") or 1)
            actual_end = int(raw.get("end") or req_start)
            out = {
                "status": "ok",
                "vault_id": vault_id,
                "source": source,
                "mode": "lines",
                "start_line": req_start,
                "end_line": actual_end,
                "total_lines": int(raw.get("total_lines") or actual_end),
                "content": raw_text,
                "text": raw_text,
                "truncated": bool(raw.get("truncated")),
                "next_start": (actual_end + 1) if raw.get("truncated") else None,
                "errata_pins": list(errata_pins or []),
            }
            out.update(meta)
            return out
        req_start = int(raw.get("start") if raw.get("start") is not None else (start_line or 1))
        clipped, actual_end, trunc, next_start = truncate_read_lines(raw_text, req_start)
        out = {
            "status": "ok",
            "vault_id": vault_id,
            "source": source,
            "mode": "lines",
            "start_line": req_start,
            "end_line": actual_end if actual_end >= req_start else req_start,
            "content": clipped,
            "text": clipped,
            "truncated": bool(trunc),
            "next_start": next_start,
            "errata_pins": list(errata_pins or []),
        }
        if raw.get("total_lines") is not None:
            out["total_lines"] = int(raw["total_lines"])
        out.update(meta)
        return out

    def citation_read(
        self,
        *,
        vault_id: str,
        source: str,
        start_line: int | None = None,
        end_line: int | None = None,
        page_num: int | None = None,
        mode: str = "lines",
        full_document: bool = False,
        heading: str = "",
    ) -> tuple[int, dict[str, Any]]:
        vid = (vault_id or "").strip()
        src = str(source or "").strip()
        clean_mode = str(mode or "lines").strip().lower()
        if not vid or not src:
            return 400, {"status": "invalid", "error": "缺少知识库 ID 或来源路径"}
        if clean_mode not in {"lines", "outline"}:
            return 400, {"status": "invalid", "error": f"不支持的读取模式 '{clean_mode}'"}

        try:
            rec = self.get_vault_record(vid)
        except KeyError:
            return 404, {"status": "not_found", "error": f"未找到知识库 '{vid}'"}

        rt = self._resolve_assistant_llm_runtime()
        cur_base = str(rt.get("base_url") or "").strip().rstrip("/")
        cur_model = str(rt.get("model") or "").strip()
        cur_local = is_local_llm_url(cur_base) if cur_base else False
        if not rt.get("ready") or not cur_base or not cur_model:
            return 403, {"status": "unauthorized", "error": "尚未配置可用的大模型"}

        with self._lock:
            data = self._load_console_data()
        asst = data.get("assistant") if isinstance(data.get("assistant"), dict) else {}
        ev = asst.get("enabled_vaults") if isinstance(asst.get("enabled_vaults"), dict) else {}
        auth_rec = ev.get(vid)
        if not isinstance(auth_rec, dict):
            return 403, {"status": "unauthorized", "error": "该知识库未开启内置问答，无法重读出处原文"}

        if rec.get("kind") != "remote":
            vpath = self.get_vault_path(vid)
            cfg = VaultConfig.load(vpath)
            try:
                assert_vault_llm_allowed(cfg, cur_base, vault_id=vid, config_dir=self.config_dir)
            except PermissionError as exc:
                return 403, {"status": "blocked", "error": str(exc)}
            svc = self.gateway.services.get(vid) or self.gateway.upsert_vault(vid, vpath)
            snap = svc._get_snapshot()

            raw: dict[str, Any] | None = None
            if full_document and clean_mode == "lines" and page_num is None:
                # Enforce ACL first using normal tool_read or local check
                admin = Principal(uid="console-admin", groups=("admin",))
                if cfg.is_source_ref(src):
                    norm_chk = cfg.normalize_source_ref(src)
                    if is_excluded_source(norm_chk, svc.exclude_patterns):
                        raw = {"error": f"Source excluded by vault policy: {norm_chk}"}
                    elif not svc.policy.can_access_source(admin, norm_chk):
                        raw = {"error": f"Access denied (无权访问): {norm_chk}"}
                elif cfg.is_wiki_ref(src):
                    for pfx in (cfg.wiki_prefix, "wiki/", "知识库/"):
                        if src.startswith(pfx):
                            w_rel = src[len(pfx):].strip()
                            break
                    else:
                        w_rel = src
                    w_norm_chk = f"{cfg.wiki_prefix}{w_rel}"
                    w_refs_chk = snap.index.get_wiki_sources(w_norm_chk)
                    if not svc.policy.can_access_wiki(admin, w_norm_chk, w_refs_chk):
                        raw = {"error": f"Access denied (无权访问): {src}"}
                if raw is None:
                    full_raw = self._read_local_full_citation_text(
                        svc=svc,
                        cfg=cfg,
                        snap=snap,
                        src=src,
                        start_line=start_line,
                        end_line=end_line,
                    )
                    if full_raw is not None:
                        full_raw["_full_document"] = True
                        raw = full_raw

            if raw is None:
                args: dict[str, Any] = {"source": src, "mode": clean_mode}
                if clean_mode == "lines":
                    if page_num is not None:
                        args["page_num"] = int(page_num)
                    else:
                        if start_line is not None:
                            args["start"] = int(start_line)
                        if end_line is not None:
                            args["end"] = int(end_line)
                raw = svc.tool_read(args, principal=Principal(uid="console-admin", groups=("admin",)))

            if "error" in raw:
                err_msg = str(raw["error"] or "读取失败")
                if (
                    full_document
                    and clean_mode == "lines"
                    and "Access denied" not in err_msg
                    and "excluded" not in err_msg
                ):
                    chk_st, chk_info = self._resolve_assistant_local_file(vault_id=vid, source=src)
                    if chk_st == 200:
                        raw = {
                            "source": str(chk_info.get("norm_source") or src),
                            "start": 1,
                            "end": 0,
                            "total_lines": 0,
                            "text": "",
                            "_full_document": True,
                        }
                if "error" in raw:
                    err_msg = str(raw["error"] or "读取失败")
                    st_code = 403 if "Access denied" in err_msg else 404
                    return st_code, {"status": "blocked" if st_code == 403 else "not_found", "error": err_msg}

            pins = _collect_local_errata_for_source(svc, src) if clean_mode == "lines" else []
            resolved_st, resolved_info = self._resolve_assistant_local_file(vault_id=vid, source=src)
            has_orig = resolved_st == 200
            fpath: Path | None = resolved_info.get("path") if has_orig else None
            file_kind = str(resolved_info.get("kind") or "") if has_orig else ""
            orig_sources = (
                list(resolved_info.get("origin_sources") or [])
                if has_orig
                else (list(raw.get("origin_sources") or []) if isinstance(raw.get("origin_sources"), list) else [])
            )
            norm_src_eff = str(resolved_info.get("norm_source") or src)
            total_pages: int | None = None
            resolved_page: int | None = int(page_num) if page_num is not None else (
                int(raw["page_num"]) if raw.get("page_num") is not None else None
            )
            if has_orig and fpath is not None and file_kind == "pdf":
                total_pages = _get_pdf_page_count(snap, norm_src_eff, fpath)
                if resolved_page is None:
                    resolved_page = _infer_pdf_page_from_mirror(
                        resolved_info.get("mirror_path"),
                        start_line,
                        heading=heading,
                    )

            hl_start = int(start_line) if start_line is not None else None
            hl_end = int(end_line) if end_line is not None else hl_start
            extra_meta: dict[str, Any] = {
                "has_original_file": has_orig,
                "source_file_kind": file_kind,
                "source_file_name": (fpath.name if fpath is not None else src.rsplit("/", 1)[-1]),
                "total_pages": total_pages,
                "resolved_page_num": resolved_page,
                "highlight_start": hl_start,
                "highlight_end": hl_end,
                "origin_sources": orig_sources,
                "can_open_native": has_orig,
                "pdftoppm_available": bool(resolve_external_tool("pdftoppm")),
                "is_remote": False,
            }
            return 200, self._format_citation_read_result(
                raw,
                vault_id=vid,
                source=src,
                mode=clean_mode,
                start_line=start_line,
                end_line=end_line,
                page_num=page_num,
                errata_pins=pins,
                extra_meta=extra_meta,
            )

        gw = str(rec.get("gateway_url") or "").strip().rstrip("/")
        rvid = str(rec.get("remote_vault_id") or vid).strip()
        tok = self.get_remote_token(vid)
        try:
            vmap = _fetch_remote_vaults_cancellable(gw, tok, cancel_token=CancelToken(), timeout=4.0)
        except RemoteGatewayError as exc:
            st = exc.status_code if exc.status_code in {401, 403} else 502
            return st, {"status": "unauthorized" if st in {401, 403} else "offline", "error": str(exc)}
        matched = vmap.get(rvid)
        if matched is None:
            return 403, {"status": "unauthorized", "error": f"远端网关未授权或不存在知识库 '{rvid}'"}

        is_sens = bool(matched.get("sensitive") is True)
        eff_egress = resolve_effective_llm_egress(str(matched.get("llm_egress") or ""), vault_sensitive=is_sens)
        if eff_egress == "forbid":
            return 403, {"status": "blocked", "error": "远端提供方已禁止大模型访问 (forbid)"}
        if (is_sens or eff_egress == "only_local") and not cur_local:
            return 403, {"status": "blocked", "error": "该远端库策略仅允许本机回环地址的模型（127.0.0.1 / localhost）"}
        if eff_egress == "undeclared":
            confs = (
                asst.get("remote_undeclared_confirmations")
                if isinstance(asst.get("remote_undeclared_confirmations"), dict)
                else {}
            )
            if not _is_undeclared_confirmed(
                confs,
                vid,
                gateway_url=gw,
                remote_vault_id=rvid,
                base_url=cur_base,
                model=cur_model,
            ):
                return 403, {"status": "unauthorized", "error": "该远端库未声明云端大模型访问策略 (undeclared)，请先完成安全确认"}

        omit_q = bool(is_sens or eff_egress == "only_local")
        payload: dict[str, Any] = {"vault": rvid, "source": src, "mode": clean_mode}
        if clean_mode == "lines":
            if page_num is not None:
                payload["page_num"] = int(page_num)
            else:
                if start_line is not None:
                    payload["start"] = int(start_line)
                if end_line is not None:
                    payload["end"] = int(end_line)
        if omit_q:
            payload["omit_query"] = True

        try:
            raw_rem = _http_json_request_cancellable(
                f"{gw}/v1/read",
                method="POST",
                token=tok,
                payload=payload,
                connect_timeout=3.0,
                read_timeout=12.0,
                cancel_token=CancelToken(),
            )
        except RemoteGatewayError as exc:
            st = exc.status_code if exc.status_code in {401, 403, 404} else 502
            return st, {"status": "offline" if st == 502 else "blocked", "error": str(exc)}
        if not isinstance(raw_rem, dict) or "error" in raw_rem:
            err_msg = str((raw_rem or {}).get("error") or "远端原文读取失败") if isinstance(raw_rem, dict) else "远端原文返回异常"
            return 404, {"status": "not_found", "error": err_msg}

        rem_origins = [
            str(x).strip()
            for x in (raw_rem.get("origin_sources") or ())
            if isinstance(x, str) and str(x).strip()
        ][:12]
        rem_meta = {
            "has_original_file": False,
            "source_file_kind": "",
            "source_file_name": src.rsplit("/", 1)[-1],
            "total_pages": None,
            "resolved_page_num": int(page_num) if page_num is not None else (
                int(raw_rem["page_num"]) if raw_rem.get("page_num") is not None else None
            ),
            "highlight_start": int(start_line) if start_line is not None else None,
            "highlight_end": int(end_line) if end_line is not None else (int(start_line) if start_line is not None else None),
            "origin_sources": rem_origins,
            "can_open_native": False,
            "pdftoppm_available": False,
            "is_remote": True,
        }
        return 200, self._format_citation_read_result(
            raw_rem,
            vault_id=vid,
            source=src,
            mode=clean_mode,
            start_line=start_line,
            end_line=end_line,
            page_num=page_num,
            extra_meta=rem_meta,
        )

    def read_assistant_source_file(
        self,
        *,
        vault_id: str,
        source: str,
    ) -> tuple[int, bytes | dict[str, Any], str, str]:
        st_code, info = self._resolve_assistant_local_file(vault_id=vault_id, source=source)
        if st_code != 200:
            return st_code, info, "", ""
        fpath: Path = info["path"]
        cfg: VaultConfig = info["cfg"]
        max_bytes = max(1024 * 1024, int(cfg.max_source_bytes or 50 * 1024 * 1024))
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            fd = os.open(str(fpath), flags)
            try:
                st = os.fstat(fd)
                if st.st_size > max_bytes:
                    return 413, {"error": f"原资料文件过大（超过 {max_bytes // (1024 * 1024)} MB 限制）"}, "", ""
                chunks: list[bytes] = []
                remaining = st.st_size
                while remaining > 0:
                    buf = os.read(fd, min(remaining, 1024 * 1024))
                    if not buf:
                        break
                    chunks.append(buf)
                    remaining -= len(buf)
                raw_bytes = b"".join(chunks)
            finally:
                os.close(fd)
        except OSError as exc:
            return 404, {"error": f"读取原资料文件失败：{exc}"}, "", ""
        return 200, raw_bytes, _guess_source_mime(fpath), fpath.name

    def render_assistant_pdf_page(
        self,
        *,
        vault_id: str,
        source: str,
        page_num: int = 0,
        dpi: int = 150,
    ) -> tuple[int, bytes | dict[str, Any], str]:
        st_code, info = self._resolve_assistant_local_file(vault_id=vault_id, source=source)
        if st_code != 200:
            return st_code, info, ""
        fpath: Path = info["path"]
        if info.get("kind") != "pdf":
            return 400, {"error": "目标文档不是 PDF 文件"}, ""

        try:
            p_zero = int(page_num)
        except (TypeError, ValueError):
            return 400, {"error": "非法的页码参数"}, ""
        if p_zero < 0 or p_zero >= 500:
            return 400, {"error": "请求的 PDF 页码超出支持范围 (0..499)"}, ""

        total_pages = _get_pdf_page_count(info["snap"], str(info.get("norm_source") or ""), fpath)
        if total_pages is not None and p_zero >= total_pages:
            return 404, {"error": f"请求第 {p_zero + 1} 页超出文档总页数 ({total_pages})"}, ""

        try:
            eff_dpi = max(72, min(240, int(dpi)))
        except (TypeError, ValueError):
            eff_dpi = 150

        try:
            mtime_ns = fpath.stat().st_mtime_ns
        except OSError as exc:
            return 404, {"error": f"无法访问 PDF 文件：{exc}"}, ""

        cache_key = (str(fpath), mtime_ns, p_zero, eff_dpi)
        with self._pdf_page_cache_lock:
            cached = self._pdf_page_cache.get(cache_key)
            if cached is not None:
                self._pdf_page_cache.move_to_end(cache_key)
                return 200, cached, "image/png"

        page_one = p_zero + 1
        img_bytes: bytes | None = None
        pdftoppm = resolve_external_tool("pdftoppm")
        with tempfile.TemporaryDirectory(prefix="wctx-pdfrender-") as td:
            td_path = Path(td)
            out_stem = td_path / f"page-{page_one:03d}"
            png_file = td_path / f"page-{page_one:03d}.png"
            if pdftoppm:
                try:
                    proc = subprocess.run(
                        [
                            pdftoppm,
                            "-png",
                            "-r",
                            str(eff_dpi),
                            "-singlefile",
                            "-f",
                            str(page_one),
                            "-l",
                            str(page_one),
                            str(fpath),
                            str(out_stem),
                        ],
                        capture_output=True,
                        timeout=30,
                        check=False,
                    )
                    if proc.returncode == 0 and png_file.is_file():
                        img_bytes = png_file.read_bytes()
                except (OSError, subprocess.TimeoutExpired):
                    img_bytes = None
            if img_bytes is None and sys.platform == "darwin" and page_one == 1 and Path("/usr/bin/sips").is_file():
                try:
                    proc = subprocess.run(
                        ["/usr/bin/sips", "-s", "format", "png", str(fpath), "--out", str(png_file)],
                        capture_output=True,
                        timeout=20,
                        check=False,
                    )
                    if proc.returncode == 0 and png_file.is_file():
                        img_bytes = png_file.read_bytes()
                except (OSError, subprocess.TimeoutExpired):
                    img_bytes = None

        if not img_bytes:
            return 404, {"error": f"PDF 第 {page_one} 页渲染失败（请确认已安装 poppler / pdftoppm）"}, ""
        if len(img_bytes) > _MAX_RENDERED_PDF_PNG_BYTES:
            return 413, {"error": "渲染后的 PDF 页面图像过大"}, ""

        with self._pdf_page_cache_lock:
            self._pdf_page_cache[cache_key] = img_bytes
            self._pdf_page_cache.move_to_end(cache_key)
            while len(self._pdf_page_cache) > _PDF_PAGE_CACHE_MAX_ENTRIES:
                self._pdf_page_cache.popitem(last=False)
        return 200, img_bytes, "image/png"

    def open_assistant_source_file(
        self,
        *,
        vault_id: str,
        source: str,
    ) -> tuple[int, dict[str, Any]]:
        st_code, info = self._resolve_assistant_local_file(vault_id=vault_id, source=source)
        if st_code != 200:
            return st_code, info
        fpath: Path = info["path"]
        try:
            if sys.platform == "darwin":
                subprocess.Popen(
                    ["open", str(fpath)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            elif os.name == "nt":
                os.startfile(str(fpath))  # type: ignore[attr-defined]
            else:
                subprocess.Popen(
                    ["xdg-open", str(fpath)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        except OSError as exc:
            return 500, {"error": f"调用系统程序打开文件失败：{exc}"}
        return 200, {"ok": True, "file_name": fpath.name}

    def read_assistant_visual_asset(
        self,
        *,
        vault_id: str,
        source: str,
        asset: str,
    ) -> tuple[int, bytes | dict[str, Any], str]:
        vid = (vault_id or "").strip()
        src = (source or "").strip()
        ast = (asset or "").strip()
        if not vid or not src or not ast:
            return 400, {"error": "缺少 vault_id、source 或 asset 参数"}, ""
        if src.startswith("补充/"):
            return 400, {"error": "记忆条目不包含图片资产"}, ""
        try:
            rec = self.get_vault_record(vid)
        except KeyError:
            return 404, {"error": f"未找到知识库 '{vid}'"}, ""
        if rec.get("kind") == "remote":
            return 400, {"error": "暂不支持远端库的原图内嵌预览"}, ""

        with self._lock:
            data = self._load_console_data()
        asst = data.get("assistant") if isinstance(data.get("assistant"), dict) else {}
        if not asst.get("enabled", True):
            return 403, {"error": "内置问答助手已被禁用"}, ""
        ev = asst.get("enabled_vaults") if isinstance(asst.get("enabled_vaults"), dict) else {}
        if not isinstance(ev.get(vid), dict):
            return 403, {"error": f"知识库 '{vid}' 尚未授权用于内置问答"}, ""

        rt = self._resolve_assistant_llm_runtime()
        cur_base = str(rt.get("base_url") or "").strip().rstrip("/")
        cur_local = is_local_llm_url(cur_base) if cur_base else False
        vpath = self.get_vault_path(vid)
        cfg = VaultConfig.load(vpath)
        try:
            assert_vault_llm_allowed(cfg, cur_base, vault_id=vid, config_dir=self.config_dir)
        except PermissionError as exc:
            return 403, {"error": str(exc)}, ""

        svc = self.gateway.services.get(vid)
        if svc is None:
            svc = self.gateway.upsert_vault(vid, vpath)
        res, _is_err = svc.tool_inspect_visual(
            {"source": src, "asset": ast},
            principal=Principal(uid="console-admin", groups=("admin",)),
        )
        if isinstance(res, dict) and "error" in res:
            err_msg = str(res["error"] or "读取图片失败")
            st_code = 403 if "Access denied" in err_msg else 404
            return st_code, {"error": err_msg}, ""
        if isinstance(res, list):
            for block in res:
                if isinstance(block, dict) and block.get("type") == "image" and block.get("data"):
                    try:
                        raw_bytes = base64.b64decode(str(block["data"]))
                    except Exception:
                        return 500, {"error": "图片数据解码失败"}, ""
                    mime = str(block.get("mimeType") or "image/png").strip() or "image/png"
                    return 200, raw_bytes, mime
        return 404, {"error": "未找到可展示的图片内容"}, ""

    def save_assistant_note(
        self,
        *,
        vault_id: str,
        mode: str = "wiki_note",
        title: str = "",
        question: str = "",
        answer: str = "",
        citations: list[dict[str, Any]] | None = None,
        memory_kind: str = "insight",
    ) -> dict[str, Any]:
        vid = (vault_id or "").strip()
        clean_mode = (mode or "wiki_note").strip().lower()
        ans_txt = (answer or "").strip()
        q_txt = (question or "").strip()
        if not vid:
            raise ValueError("请选择目标本地知识库")
        if clean_mode not in {"wiki_note", "memory"}:
            raise ValueError(f"不支持的沉淀模式：{clean_mode}")
        if not ans_txt:
            raise ValueError("回答内容为空，无法沉淀")

        rec = self.get_vault_record(vid)
        if rec.get("kind") == "remote":
            raise ValueError("远端只读库不支持直接沉淀，请选择本地知识库")
        vpath = self.get_vault_path(vid)

        clean_title = (title or "").strip()
        if not clean_title:
            clean_title = (q_txt[:40].strip() if q_txt else "") or "问答沉淀笔记"

        related_sources: list[str] = []
        seen_src: set[str] = set()
        clean_cits: list[dict[str, Any]] = []
        for c in citations or []:
            if not isinstance(c, dict):
                continue
            clean_cits.append(c)
            c_vid = str(c.get("vault_id") or "").strip()
            c_layer = str(c.get("layer") or "").strip().lower()
            if (c_vid and c_vid != vid) or c_layer == "memory":
                continue
            s = str(c.get("source") or "").strip()
            if s and not s.startswith("补充/") and s not in seen_src:
                seen_src.add(s)
                related_sources.append(s)

        if clean_mode == "memory":
            mem_text = f"【{clean_title}】\n{ans_txt}"
            if len(mem_text) > 1600:
                mem_text = mem_text[:1597].rstrip() + "..."
            item = self.create_memory(
                vid,
                text=mem_text,
                kind=(memory_kind or "insight").strip() or "insight",
                related_sources=related_sources[:12],
                tags=["assistant-saved"],
                author="assistant",
            )
            return {
                "ok": True,
                "mode": "memory",
                "vault_id": vid,
                "note_id": str(item.get("note_id") or item.get("id") or ""),
                "title": clean_title,
                "item": item,
            }

        # wiki_note mode: write strictly inside cfg.wiki_root (NEVER cfg.sources_root)
        cfg = VaultConfig.load(vpath)
        wiki_root = cfg.wiki_root
        wiki_root.mkdir(parents=True, exist_ok=True)

        slug = re.sub(r"[\\/:*?\"<>|\s]+", "-", clean_title)
        slug = re.sub(r"-+", "-", slug).strip(".-_")[:60]
        if not slug:
            slug = f"assistant-note-{time.strftime('%Y%m%d-%H%M%S')}"
        note_path = wiki_root / f"{slug}.md"
        used_suffix: int | None = None
        suffix = 2
        while note_path.exists():
            used_suffix = suffix
            note_path = wiki_root / f"{slug}-{suffix}.md"
            suffix += 1
        doc_title = f"{clean_title} ({used_suffix})" if used_suffix is not None else clean_title

        def _yaml_esc(val: str) -> str:
            return val.replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")

        today_str = time.strftime("%Y-%m-%d")
        yaml_title = _yaml_esc(doc_title)
        fm_lines = [
            "---",
            f'title: "{yaml_title}"',
            "type: note",
            "status: draft",
            f"updated: {today_str}",
        ]
        if related_sources:
            fm_lines.append("sources:")
            for s in related_sources[:20]:
                fm_lines.append(f'  - "{_yaml_esc(s)}"')
        else:
            fm_lines.append("sources: []")
        fm_lines.append("---")

        body_parts = ["\n".join(fm_lines), f"# {doc_title}"]
        if q_txt:
            body_parts.append(f"## 问题\n\n{q_txt}")
        body_parts.append(f"## 结论\n\n{ans_txt}")
        if clean_cits:
            ref_lines = ["## 参考出处", ""]
            for c in clean_cits:
                n_val = c.get("n")
                s_val = str(c.get("source") or "").strip()
                h_val = str(c.get("heading") or "").strip()
                v_val = str(c.get("vault_name") or c.get("vault_id") or "").strip()
                loc = ""
                if c.get("line_start") is not None:
                    le = c.get("line_end") if c.get("line_end") is not None else c.get("line_start")
                    loc = f"L{c['line_start']}-L{le}"
                elif c.get("page_num") is not None:
                    loc = f"Page {int(c['page_num']) + 1}"
                meta_bits = [b for b in (v_val, h_val, loc) if b]
                meta_str = f" ({' · '.join(meta_bits)})" if meta_bits else ""
                prefix = f"[{n_val}] " if n_val is not None else ""
                ref_lines.append(f"- {prefix}{s_val}{meta_str}")
            body_parts.append("\n".join(ref_lines))

        note_path.write_text("\n\n".join(body_parts) + "\n", encoding="utf-8")
        rel_path = note_path.relative_to(vpath).as_posix()

        if cfg.catalog_path.exists():
            try:
                cat_text = cfg.catalog_path.read_text(encoding="utf-8")
                rel_in_wiki = note_path.relative_to(wiki_root).as_posix()
                entry_line = f"- [{doc_title}]({rel_in_wiki}) — 问答沉淀 ({today_str})"
                if rel_in_wiki not in cat_text:
                    sep = "\n" if cat_text.endswith("\n") or not cat_text else "\n\n"
                    cfg.catalog_path.write_text(cat_text + sep + entry_line + "\n", encoding="utf-8")
            except OSError:
                pass

        try:
            snapshot_wiki_hashes(vpath, page=rel_path)
        except Exception:
            pass
        rebuild_index(vpath)
        self.gateway.upsert_vault(vid, vpath)
        self._compile_plan_cache.pop(vid, None)

        return {
            "ok": True,
            "mode": "wiki_note",
            "vault_id": vid,
            "path": rel_path,
            "filename": note_path.name,
            "title": doc_title,
        }

    # -- Sandboxed Office & Document Studio Workspace Helpers ---------------- #

    def _resolve_workspace_id(
        self,
        *,
        conv_id: str = "",
        ephemeral_ws_id: str = "",
        ws_id: str = "",
        create_if_missing: bool = True,
    ) -> tuple[str, bool]:
        eph = str(ephemeral_ws_id or "").strip()
        raw_ws = str(ws_id or "").strip()
        cid = str(conv_id or "").strip()

        if eph:
            clean_eph = _validate_ws_id(eph)
            if self.workspaces.is_ephemeral(clean_eph):
                self.workspaces.touch_ephemeral(clean_eph)
                return clean_eph, True
            if create_if_missing:
                created = self.workspaces.create_ephemeral_workspace(clean_eph)
                return created, True
            raise KeyError(f"无痕工作区 '{clean_eph}' 不存在或已关闭")

        if raw_ws:
            clean_ws = _validate_ws_id(raw_ws)
            if self.workspaces.is_ephemeral(clean_ws):
                self.workspaces.touch_ephemeral(clean_ws)
                return clean_ws, True
            if self.conversations.is_tombstoned(clean_ws):
                raise KeyError(f"对话 '{clean_ws}' 已被删除")
            ws_dir = self.workspaces.get_workspace_dir(clean_ws)
            if not (ws_dir / "doc.ir.json").is_file() and not create_if_missing:
                raise KeyError(f"工作区 '{clean_ws}' 不存在")
            self.workspaces.open_workspace(clean_ws)
            return clean_ws, False

        if cid:
            clean_cid = _validate_ws_id(cid)
            if self.conversations.is_tombstoned(clean_cid):
                raise KeyError(f"对话 '{clean_cid}' 已被删除")
            ws_dir = self.workspaces.get_workspace_dir(clean_cid)
            if not (ws_dir / "doc.ir.json").is_file() and not create_if_missing:
                raise KeyError(f"工作区 '{clean_cid}' 不存在")
            self.workspaces.open_workspace(clean_cid)
            return clean_cid, False

        raise ValueError("缺少 conv_id、ephemeral_ws_id 或 ws_id 参数")

    def _list_workspace_artifacts(self, ws_id: str, fallback_rev: int = 0) -> list[dict[str, Any]]:
        ws_dir = self.workspaces.get_workspace_dir(ws_id)
        art_dir = ws_dir / "artifacts"
        if not art_dir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for p in sorted(art_dir.iterdir()):
            if not p.is_file() or p.name.endswith(".meta.json"):
                continue
            ext = p.suffix.lstrip(".").lower()
            if ext not in {"docx", "xlsx", "pptx", "md", "pdf"}:
                continue
            aid = p.stem
            meta: dict[str, Any] = {}
            meta_p = art_dir / f"{aid}.meta.json"
            if meta_p.is_file():
                try:
                    loaded = json.loads(meta_p.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        meta = loaded
                except (OSError, ValueError):
                    pass
            try:
                size_b = int(meta.get("bytes") if meta.get("bytes") is not None else p.stat().st_size)
            except OSError:
                size_b = 0
            items.append({
                "aid": aid,
                "artifact_id": aid,
                "ext": ext,
                "format": ext,
                "title": str(meta.get("title") or aid),
                "rev": int(meta.get("rev") if meta.get("rev") is not None else fallback_rev),
                "bytes": size_b,
                "updated_at": str(meta.get("updated_at") or ""),
            })
        items.sort(key=lambda x: (x.get("updated_at") or "", x.get("aid") or ""), reverse=True)
        return items

    def _list_workspace_snapshots(self, ws_id: str) -> list[dict[str, Any]]:
        ws_dir = self.workspaces.get_workspace_dir(ws_id)
        snap_dir = ws_dir / "snapshots"
        if not snap_dir.is_dir():
            return []
        snaps: list[dict[str, Any]] = []
        for p in snap_dir.glob("rev_*.json"):
            if not p.is_file():
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            try:
                rev_n = int(data.get("rev") if data.get("rev") is not None else p.stem.split("_", 1)[1])
            except (ValueError, IndexError):
                continue
            snaps.append({
                "rev": rev_n,
                "title": str(data.get("title") or ""),
                "updated_at": str(data.get("updated_at") or ""),
                "block_count": len(data.get("blocks") or []),
                "restored_from_rev": data.get("restored_from_rev"),
            })
        snaps.sort(key=lambda s: int(s["rev"]), reverse=True)
        return snaps

    def _build_workspace_payload(self, ws_id: str) -> dict[str, Any]:
        ir = self.workspaces.read_ir(ws_id)
        rev = int(ir.get("rev") or 0)
        ephemeral = self.workspaces.is_ephemeral(ws_id)
        meta = ir.get("metadata") if isinstance(ir.get("metadata"), dict) else {}
        return {
            "status": "ok",
            "ws_id": ws_id,
            "ephemeral": ephemeral,
            "rev": rev,
            "title": str(ir.get("title") or ""),
            "doc_type": str(meta.get("doc_type") or "markdown"),
            "blocks": list(ir.get("blocks") or []),
            "pending_hunks": list(ir.get("pending_hunks") or []),
            "artifacts": self._list_workspace_artifacts(ws_id, fallback_rev=rev),
            "snapshots": self._list_workspace_snapshots(ws_id),
        }

    @staticmethod
    def _blocks_to_markdown(title: str, blocks: list[dict[str, Any]]) -> str:
        parts: list[str] = []
        clean_title = str(title or "").strip()
        first_txt = str(blocks[0].get("text") or "").strip() if blocks else ""
        if clean_title and not first_txt.startswith(f"# {clean_title}"):
            parts.append(f"# {clean_title}")
        for blk in blocks or []:
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or "paragraph").strip().lower()
            txt = str(blk.get("text") or "").strip()
            if not txt:
                continue
            if btype == "heading" and not txt.startswith("#"):
                lvl = max(1, min(6, int(blk.get("level") or 2)))
                parts.append(f"{'#' * lvl} {txt}")
            elif btype == "quote" and not txt.startswith(">"):
                parts.append("\n".join(f"> {ln}" for ln in txt.splitlines()))
            elif btype == "code" and not txt.startswith("```"):
                parts.append(f"```\n{txt}\n```")
            else:
                parts.append(txt)
        return "\n\n".join(parts).strip()

    @staticmethod
    def _markdown_tables_to_sheets(title: str, md_text: str) -> list[dict[str, Any]]:
        lines = (md_text or "").splitlines()
        sheets: list[dict[str, Any]] = []
        i = 0
        while i < len(lines):
            stripped = lines[i].strip()
            if "|" in stripped and i + 1 < len(lines) and re.match(r"^\s*\|?[\s:-]+\|[\s|:-]*\s*$", lines[i + 1]):
                rows: list[list[str]] = []
                while i < len(lines) and "|" in lines[i]:
                    raw_row = lines[i].strip()
                    if re.match(r"^\|?[\s:-]+\|[\s|:-]*$", raw_row):
                        i += 1
                        continue
                    inner = raw_row[1:] if raw_row.startswith("|") else raw_row
                    if inner.endswith("|") and not inner.endswith("\\|"):
                        inner = inner[:-1]
                    cells = [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", inner)]
                    rows.append(cells)
                    i += 1
                if rows:
                    sheets.append({
                        "name": f"Table{len(sheets) + 1}",
                        "headers": rows[0],
                        "rows": rows[1:],
                    })
                continue
            i += 1
        if sheets:
            return sheets
        body_lines = [[ln.strip()] for ln in (md_text or "").splitlines() if ln.strip()]
        return [{
            "name": (title or "Document")[:31] or "Document",
            "headers": [title or "Content"],
            "rows": body_lines or [[""]],
        }]

    @staticmethod
    def _markdown_to_slides(title: str, md_text: str) -> list[dict[str, Any]]:
        slides: list[dict[str, Any]] = []
        cur_title = title or "演示文稿"
        cur_bullets: list[str] = []
        cur_paras: list[str] = []
        for raw in (md_text or "").splitlines():
            s = raw.strip()
            if not s:
                continue
            m_h = re.match(r"^#{1,6}\s+(.*)$", s)
            if m_h:
                if cur_bullets or cur_paras:
                    slides.append({"title": cur_title, "bullets": cur_bullets, "paragraphs": cur_paras})
                    cur_bullets = []
                    cur_paras = []
                cur_title = m_h.group(1).strip()
                continue
            m_b = re.match(r"^[-*+]\s+(.*)$", s)
            if m_b:
                cur_bullets.append(m_b.group(1).strip())
            else:
                cur_paras.append(s)
        if cur_bullets or cur_paras or not slides:
            slides.append({"title": cur_title, "bullets": cur_bullets, "paragraphs": cur_paras})
        return slides

    def import_vault_urls(
        self,
        *,
        vault_id: str,
        urls: list[str],
        folder: str = "",
        overwrite: bool = False,
    ) -> dict[str, Any]:
        vid = (vault_id or "").strip()
        if not vid:
            raise ValueError("请选择目标本地知识库")
        rec = self.get_vault_record(vid)
        if rec.get("kind") == "remote":
            raise ValueError("远端只读库不支持直接导入网页链接，请选择本地知识库")
        if rec.get("source_type") in READONLY_SYNC_SOURCE_TYPES:
            raise ValueError("只读同步库不支持直接导入网页链接，请选择本地知识库")
        vpath = self.get_vault_path(vid)
        res = import_urls_to_vault(
            vpath,
            urls,
            folder=folder,
            overwrite=overwrite,
        )
        if int(res.get("imported_count") or 0) > 0:
            self.gateway.upsert_vault(vid, vpath)
            self._compile_plan_cache.pop(vid, None)
            self._unsynced_cache.pop(vid, None)
        res["vault_id"] = vid
        return res

    def import_vault_content(
        self,
        *,
        vault_id: str,
        content: str,
        source_url: str = "",
        title: str = "",
        content_format: str = "auto",
        folder: str = "",
        overwrite: bool = False,
    ) -> dict[str, Any]:
        vid = (vault_id or "").strip()
        if not vid:
            raise ValueError("请选择目标本地知识库")
        rec = self.get_vault_record(vid)
        if rec.get("kind") == "remote":
            raise ValueError("远端只读库不支持直接导入剪藏内容，请选择本地知识库")
        if rec.get("source_type") in READONLY_SYNC_SOURCE_TYPES:
            raise ValueError("只读同步库不支持直接导入剪藏内容，请选择本地知识库")
        vpath = self.get_vault_path(vid)
        res = import_raw_content_to_vault(
            vpath,
            content=content,
            source_url=source_url,
            title=title,
            content_format=content_format,
            folder=folder,
            overwrite=overwrite,
            config_dir=self.config_dir,
        )
        if int(res.get("imported_count") or 0) > 0:
            self.gateway.upsert_vault(vid, vpath)
            self._compile_plan_cache.pop(vid, None)
            self._unsynced_cache.pop(vid, None)
        res["vault_id"] = vid
        return res

    def prepare_assistant_ask(self, vault_id: str) -> tuple[dict[str, Any], VaultConfig, dict[str, Any]]:
        vid = (vault_id or "").strip()
        if not vid:
            raise ValueError("缺少知识库 ID")
        rec = self.get_vault_record(vid)
        if rec.get("kind") == "remote":
            raise ValueError("远端挂载库暂不支持内置问答")
        rt = self._resolve_assistant_llm_runtime()
        cur_base = str(rt.get("base_url") or "").strip().rstrip("/")
        cur_model = str(rt.get("model") or "").strip()

        with self._lock:
            data = self._load_console_data()
        asst = data.get("assistant") if isinstance(data.get("assistant"), dict) else {}
        enabled_vaults = asst.get("enabled_vaults") if isinstance(asst.get("enabled_vaults"), dict) else {}
        auth_rec = enabled_vaults.get(vid)
        if not isinstance(auth_rec, dict):
            raise PermissionError("该知识库尚未开启内置问答，请先授权开启")

        vpath = self.get_vault_path(vid)
        cfg = VaultConfig.load(vpath)
        assert_vault_llm_allowed(cfg, cur_base, vault_id=vid, config_dir=self.config_dir)
        if not rt.get("ready"):
            raise ValueError("尚未配置可用的大模型")
        return rt, cfg, rec

    def inspect_playground(
        self,
        *,
        vault_id: str,
        question: str,
        mode: str = "wiki_context",
        principal_spec: dict[str, Any] | None = None,
        expanded_terms: list[str] | None = None,
        max_tokens: int | None = None,
        record_telemetry: bool = True,
    ) -> dict[str, Any]:
        q = (question or "").strip()
        if not q:
            raise ValueError("请输入测试问题或检索关键词")
        rec = self.get_vault_record(vault_id)
        kind = "remote" if rec.get("kind") == "remote" else "local"
        caps = _vault_capabilities(kind)

        if kind == "remote":
            if mode != "wiki_context":
                return {
                    "kind": "remote",
                    "capabilities": caps,
                    "mode": mode,
                    "unsupported": True,
                    "message": "远端挂载库仅开放客户端 /v1/context 实测模式；底层分词与 ACL Shadow Diff 需在提供方主机本地控制台执行。",
                }
            res = self.query_registered_vault(vault_id, q, max_tokens=max_tokens)
            return {
                "kind": "remote",
                "capabilities": caps,
                "mode": "wiki_context",
                "principal": {"uid": str(rec.get("remote_uid") or "remote-token"), "groups": list(rec.get("remote_groups") or [])},
                "result": res,
                "shadow_diff": None,
            }

        vpath = self.get_vault_path(vault_id)
        svc = self.gateway.services.get(vault_id) or self.gateway.upsert_vault(vault_id, vpath)

        target_principal, spec_kind = self._resolve_playground_principal(principal_spec)

        if mode == "wiki_route":
            r_out = route_query(q)
            return {
                "kind": "local",
                "capabilities": caps,
                "mode": "wiki_route",
                "result": r_out,
            }

        if mode == "wiki_search":
            if not target_principal.can_access_vault(vault_id):
                return {
                    "kind": "local",
                    "capabilities": caps,
                    "mode": "wiki_search",
                    "vault_denied": True,
                    "result": {"hits": [], "wiki_hits": []},
                }
            res = svc.tool_search({"query": q, "k": 10}, principal=target_principal)
            return {
                "kind": "local",
                "capabilities": caps,
                "mode": "wiki_search",
                "principal": {"uid": target_principal.uid, "groups": list(target_principal.groups)},
                "result": res,
            }

        # Default: full 4-layer X-Ray + ACL Shadow Diff (`wiki_context`)
        snap = svc._get_snapshot()
        admin_principal = Principal(uid="playground-admin", groups=("admin",), allowed_vaults=("*",))
        admin_out = svc.context_engine.build(
            snap,
            q,
            expanded_terms=expanded_terms,
            max_tokens=max_tokens,
            principal=admin_principal,
            resolve_mirror_fn=lambda s, r: svc._resolve_mirror_jailed(snap, s, r),
            exclude_patterns=svc.exclude_patterns,
            include_debug=True,
        )

        vault_denied = not target_principal.can_access_vault(vault_id)
        if spec_kind == "admin":
            target_out = admin_out
        elif vault_denied:
            target_out = {
                "vault": svc.cfg.name,
                "generation_id": snap.generation_id,
                "route": admin_out.get("route", "fact"),
                "elapsed_ms": 0.0,
                "wiki_count": 0,
                "primary_count": 0,
                "memory_count": 0,
                "acl_filtered_count": len(admin_out.get("wiki_hits") or []) + len(admin_out.get("primary_hits") or []),
                "wiki_hits": [],
                "primary_hits": [],
                "memory_hits": [],
                "missing_concepts": [],
                "context_markdown": f"403 Forbidden: Principal '{target_principal.uid}' is not authorized to access vault '{vault_id}'.",
                "acl_shadow_blocked": [],
            }
        else:
            target_out = svc.context_engine.build(
                snap,
                q,
                expanded_terms=expanded_terms,
                max_tokens=max_tokens,
                principal=target_principal,
                resolve_mirror_fn=lambda s, r: svc._resolve_mirror_jailed(snap, s, r),
                exclude_patterns=svc.exclude_patterns,
                include_debug=True,
            )

        omit_q = is_private_vault(svc.cfg, vault_id=vault_id, config_dir=self.config_dir)
        if record_telemetry:
            self.telemetry.record({
                "client": "playground",
                "mode": "playground",
                "principal_uid": target_principal.uid,
                "vault_id": vault_id,
                "tool": "wiki_context",
                "query": "" if omit_q else q,
                "omit_query": omit_q,
                "route": str(target_out.get("route") or ""),
                "elapsed_ms": float(target_out.get("elapsed_ms") or 0.0),
                "wiki_count": int(target_out.get("wiki_count") or 0),
                "primary_count": int(target_out.get("primary_count") or 0),
                "memory_count": int(target_out.get("memory_count") or 0),
                "acl_filtered_count": int(target_out.get("acl_filtered_count") or 0),
                "missing_concepts": target_out.get("missing_concepts") or [],
                "hit_sources": [
                    str(h.get("source"))
                    for h in (*(target_out.get("wiki_hits") or []), *(target_out.get("primary_hits") or []))
                    if isinstance(h, dict) and h.get("source")
                ],
                "is_error": False,
            })

        return {
            "kind": "local",
            "capabilities": caps,
            "mode": "wiki_context",
            "vault_denied": vault_denied,
            "principal": {
                "uid": target_principal.uid,
                "groups": list(target_principal.groups),
                "allowed_vaults": list(target_principal.allowed_vaults),
            },
            "result": target_out,
            "admin_baseline": {
                "wiki_count": admin_out.get("wiki_count", 0),
                "primary_count": admin_out.get("primary_count", 0),
                "memory_count": admin_out.get("memory_count", 0),
                "wiki_sources": [h.get("source") for h in (admin_out.get("wiki_hits") or [])],
                "primary_sources": [h.get("source") for h in (admin_out.get("primary_hits") or [])],
            },
            "shadow_blocked": target_out.get("acl_shadow_blocked") or [],
        }

    # -- OTP Pairing & Network Discovery ------------------------------------ #

    def create_pairing_ticket(
        self,
        *,
        token_id: str | None = None,
        allowed_vaults: list[str] | None = None,
        groups: list[str] | None = None,
        llm_egress_policy: str = "",
        scopes: list[str] | None = None,
        ttl_sec: int = 300,
        auto_start_gateway: bool = True,
        allow_loopback: bool = False,
        urls_override: list[str] | None = None,
    ) -> dict[str, Any]:
        status = self.get_lan_gateway_status()
        if not status["running"] and auto_start_gateway:
            status = self.start_lan_gateway(host="0.0.0.0", port=int(status.get("port") or 8090))

        port = int(status.get("port") or 8090)
        bind_host = str(status.get("bind_host") or "").strip().lower()
        is_loopback_bind = bind_host in {"127.0.0.1", "localhost", "::1"}
        urls: list[str] = []
        if isinstance(urls_override, list):
            for raw_u in urls_override:
                clean_u = str(raw_u or "").strip().rstrip("/")
                if clean_u and clean_u not in urls:
                    urls.append(clean_u)
        if not urls:
            if is_loopback_bind:
                if allow_loopback:
                    urls.append(f"http://127.0.0.1:{port}")
            else:
                urls.extend(status.get("lan_urls") or [])
                ts = discover_tailscale_peers()
                for tip in ts.get("self_ips") or []:
                    u = f"http://{tip}:{port}"
                    if u not in urls:
                        urls.append(u)
                if allow_loopback and f"http://127.0.0.1:{port}" not in urls:
                    urls.append(f"http://127.0.0.1:{port}")
        if not urls:
            raise ValueError("未检测到可用的局域网或 Tailscale IP 地址，无法生成配对码")

        clean_tid = str(token_id or "").strip()
        bound_label = ""
        bound_sha = ""
        if clean_tid:
            with self._lock:
                with file_lock(self.state_lock_file, blocking=True):
                    _raw_tok, pub_rec = _resolve_bound_pairing_token_locked(
                        self.config_dir,
                        self.tokens_file,
                        clean_tid,
                    )
                    tdata = self._load_tokens_doc()
                    for i, row in enumerate(tdata.get("tokens") or []):
                        if isinstance(row, dict) and str(row.get("id") or f"tok_{i}") == clean_tid:
                            bound_sha = str(row.get("token_sha256") or "").strip()
                            break
            av = list(pub_rec.get("allowed_vaults") or ["*"])
            grps = [str(x).strip() for x in (pub_rec.get("groups") or ["reader"]) if str(x).strip()] or ["reader"]
            eff_egress = normalize_llm_egress_policy(str(pub_rec.get("llm_egress_policy") or ""))
            eff_scopes = list(pub_rec.get("scopes") or ["kb:context"])
            bound_label = str(pub_rec.get("label") or pub_rec.get("uid") or clean_tid)
        else:
            eff_scopes = list(normalize_token_scopes(scopes, default=DEFAULT_FILE_TOKEN_SCOPES)) if scopes is not None else None
            scopes_for_check = eff_scopes if eff_scopes is not None else list(DEFAULT_FILE_TOKEN_SCOPES)
            needs_vaults = any(sc == "kb:context" for sc in scopes_for_check)
            grps, av = resolve_groups_and_vaults(
                groups,
                allowed_vaults,
                group_vaults=self.get_group_vaults(),
                strict=True,
            )
            if not av and needs_vaults:
                raise ValueError("至少需要指定一个授权知识库")
            eff_egress = normalize_llm_egress_policy(llm_egress_policy)

        res = self.pairing.create_pairing_code(
            host_label=socket.gethostname(),
            instance_id=self.instance_id,
            fp=self.fp,
            urls=urls,
            allowed_vaults=av,
            groups=grps,
            llm_egress_policy=eff_egress,
            scopes=eff_scopes,
            token_id=clean_tid,
            token_sha256=bound_sha,
            ttl_sec=ttl_sec,
            allow_loopback=allow_loopback,
        )
        if clean_tid:
            res["token_id"] = clean_tid
            res["token_label"] = bound_label
            res["allowed_vaults"] = av
        return res

    def redeem_pairing_ticket(self, otp_id: str, otp_secret: str, client_label: str = "Paired Device") -> dict[str, Any]:
        grant = self.pairing.redeem_otp(otp_id, otp_secret)
        bound_tid = str(grant.get("token_id") or "").strip()
        if bound_tid:
            with self._lock:
                with file_lock(self.state_lock_file, blocking=True):
                    raw_tok, pub_rec = _resolve_bound_pairing_token_locked(
                        self.config_dir,
                        self.tokens_file,
                        bound_tid,
                        expected_sha256=str(grant.get("token_sha256") or ""),
                    )
            self.token_registry.force_reload()
            return {
                "token": raw_tok,
                "record": pub_rec,
                "instance_id": self.instance_id,
                "fp": self.fp,
            }
        clean_lbl = (client_label or "Paired Device").strip()[:48]
        uid_slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", clean_lbl.lower()).strip("-") or "peer"
        tok_res = self.create_token(
            uid=f"peer-{uid_slug}-{secrets.token_hex(2)}",
            label=f"Paired: {clean_lbl}",
            groups=grant["groups"],
            allowed_vaults=grant["allowed_vaults"],
            llm_egress_policy=str(grant.get("llm_egress_policy") or ""),
            scopes=list(grant.get("scopes") or ["kb:context"]),
        )
        return {
            "token": tok_res["token"],
            "record": tok_res["record"],
            "instance_id": self.instance_id,
            "fp": self.fp,
        }

    def connect_with_pairing_code(
        self,
        *,
        code: str,
        client_label: str = "",
        selected_remote_ids: list[str] | None = None,
        sync_clients: bool = False,
        allow_loopback: bool = False,
    ) -> dict[str, Any]:
        parsed = decode_pairing_code(code, allow_loopback=allow_loopback)
        best_url, probe_meta = probe_verified_pairing_endpoint(
            parsed["urls"],
            expected_instance_id=parsed["instance_id"],
            expected_fp=parsed["fp"],
        )
        lbl = (client_label or socket.gethostname()).strip()
        exchanged = _http_json_request(
            f"{best_url}/v1/pair/exchange",
            method="POST",
            payload={
                "otp_id": parsed["otp_id"],
                "otp_secret": parsed["otp_secret"],
                "client_label": lbl,
            },
            timeout=5.0,
        )
        new_token = str(exchanged.get("token") or "").strip()
        if not new_token:
            raise ValueError("配对交换未返回有效令牌")

        res = self.connect_remote_gateway(
            gateway_url=best_url,
            token=new_token,
            selected_remote_ids=selected_remote_ids,
            sync_clients=sync_clients,
        )
        # Update remotes.json v2 node metadata for failover & TOFU tracking
        conn_ids = {c["id"] for c in res.get("connected_vaults") or []}

        def _mut_pair_meta(tx: _StateTx) -> None:
            rem_doc = tx.remotes if isinstance(tx.remotes, dict) else {"version": 2, "credentials": {}, "nodes": {}}
            nodes = dict(rem_doc.get("nodes") or {})
            nodes[parsed["instance_id"]] = {
                "instance_id": parsed["instance_id"],
                "host": parsed["host"],
                "fp": parsed["fp"],
                "urls": parsed["urls"],
                "active_url": best_url,
                "latency_ms": probe_meta["latency_ms"],
                "last_seen_at": _now_iso(),
            }
            rem_doc["nodes"] = nodes
            tx.remotes = rem_doc
            tx.save_remotes = True

            changed = False
            for v in tx.console.get("vaults") or []:
                if isinstance(v, dict) and v.get("id") in conn_ids:
                    v["instance_id"] = parsed["instance_id"]
                    changed = True
            tx.save_console = changed

        self._mutate_state(_mut_pair_meta, touch_remotes=True)

        return {
            **res,
            "paired_host": parsed["host"],
            "instance_id": parsed["instance_id"],
            "fp": parsed["fp"],
            "latency_ms": probe_meta["latency_ms"],
        }

    def discover_network(self, *, force_refresh: bool = False) -> dict[str, Any]:
        with ThreadPoolExecutor(max_workers=2) as pool:
            ts_fut = pool.submit(discover_tailscale_peers, force_refresh=force_refresh)
            udp_fut = pool.submit(probe_lan_udp, self_instance_id=self.instance_id)
            ts_res = ts_fut.result()
            udp_res = udp_fut.result()
        with self._lock:
            rem_doc = self._load_remotes_doc()
            nodes = list((rem_doc.get("nodes") or {}).values())
        return {
            "self_instance_id": self.instance_id,
            "self_fp": self.fp,
            "lan_ips": detect_lan_ips(),
            "tailscale": ts_res,
            "lan_peers": udp_res,
            "paired_nodes": nodes,
        }

    # -- Tokens & Role Prefix ACL ------------------------------------------- #

    def list_tokens_public(self) -> list[dict[str, Any]]:
        with self._lock:
            doc = self._load_tokens_doc()
            secret_map = _load_token_secrets(self.config_dir)
        out: list[dict[str, Any]] = []
        for idx, row in enumerate(doc.get("tokens") or []):
            if not isinstance(row, dict):
                continue
            tid = str(row.get("id") or f"tok_{idx}")
            preview = str(row.get("token_preview") or "")
            if not preview and row.get("token_sha256"):
                preview = f"sha256:{str(row['token_sha256'])[:10]}…"
            elif not preview and row.get("token"):
                t_raw = str(row["token"])
                preview = f"{t_raw[:7]}…{t_raw[-4:]}" if len(t_raw) > 12 else "••••••"
            exp_str = str(row.get("expires_at") or "").strip()
            out.append({
                "id": tid,
                "label": str(row.get("label") or row.get("uid") or ""),
                "uid": str(row.get("uid") or ""),
                "token_preview": preview,
                "groups": [str(g) for g in (row.get("groups") or ["all"])],
                "allowed_vaults": (
                    [str(v) for v in row["allowed_vaults"]]
                    if isinstance(row.get("allowed_vaults"), list)
                    else ["*"]
                ),
                "scopes": list(normalize_token_scopes(row.get("scopes"), default=DEFAULT_FILE_TOKEN_SCOPES)),
                "disabled": bool(row.get("disabled") is True),
                "created_at": to_shanghai_iso(str(row.get("created_at") or "")),
                "expires_at": to_shanghai_iso(exp_str),
                "expired": is_token_expired(exp_str),
                "copyable": self._secret_matches(row, secret_map.get(tid)),
                "llm_egress_policy": normalize_llm_egress_policy(row.get("llm_egress_policy")),
            })
        return out

    @staticmethod
    def _secret_matches(row: dict[str, Any], raw_secret: str | None) -> bool:
        """A stored raw secret is only valid while it still hashes to the record's current SHA-256."""
        if not raw_secret:
            return False
        expected = str(row.get("token_sha256") or "")
        if expected:
            return secrets.compare_digest(_sha256_hex(raw_secret), expected)
        legacy = str(row.get("token") or "")
        return bool(legacy) and secrets.compare_digest(raw_secret, legacy)

    def reveal_token(self, token_id: str) -> dict[str, Any]:
        """Return the raw secret of an issued token for one-click copy (admin console only)."""
        with self._lock:
            doc = self._load_tokens_doc()
            secret_map = _load_token_secrets(self.config_dir)
        for i, r in enumerate(doc.get("tokens") or []):
            if not isinstance(r, dict) or str(r.get("id") or f"tok_{i}") != token_id:
                continue
            raw = secret_map.get(token_id) or str(r.get("token") or "")
            if not self._secret_matches(r, raw):
                raise ValueError("该密钥创建于旧版本，本机未保存原文，无法复制；可点「重置密钥」生成可复制的新密钥")
            return {"id": token_id, "token": raw}
        raise KeyError(f"Unknown token_id '{token_id}'")

    def create_token(
        self,
        *,
        uid: str,
        label: str = "",
        groups: list[str] | None = None,
        allowed_vaults: list[str] | None = None,
        expires_at: str = "",
        llm_egress_policy: str = "",
        scopes: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            res = _mint_token_into_file(
                self.tokens_file,
                self.state_lock_file,
                uid=uid,
                label=label,
                groups=groups,
                allowed_vaults=allowed_vaults,
                expires_at=expires_at,
                llm_egress_policy=llm_egress_policy,
                scopes=scopes,
            )
        self.token_registry.force_reload()
        return res

    def update_token(
        self,
        token_id: str,
        *,
        label: str | None = None,
        groups: list[str] | None = None,
        allowed_vaults: list[str] | None = None,
        disabled: bool | None = None,
        expires_at: str | None = None,
        llm_egress_policy: str | None = None,
        scopes: list[str] | None = None,
    ) -> bool:
        exp_norm = normalize_expires_at(expires_at) if expires_at is not None else None
        egress_norm = normalize_llm_egress_policy(llm_egress_policy) if llm_egress_policy is not None else None
        scopes_norm = list(normalize_token_scopes(scopes, default=DEFAULT_FILE_TOKEN_SCOPES)) if scopes is not None else None
        with self._lock:
            doc = self._load_tokens_doc()
            group_cfg = normalize_group_vaults(doc.get("group_vaults"))
            found = False
            for i, r in enumerate(doc["tokens"]):
                if not isinstance(r, dict):
                    continue
                rid = str(r.get("id") or f"tok_{i}")
                if rid == token_id:
                    r["id"] = rid
                    if label is not None:
                        r["label"] = str(label).strip()[:80] or str(r.get("uid") or rid)
                    cur_groups = [str(g).strip() for g in (r.get("groups") or ["all"]) if str(g).strip()]
                    cur_av = (
                        [str(v).strip() for v in r["allowed_vaults"] if str(v).strip()]
                        if isinstance(r.get("allowed_vaults"), list)
                        else ["*"]
                    )
                    sub_groups = (
                        [str(g).strip() for g in groups if str(g).strip()]
                        if groups is not None
                        else None
                    )
                    sub_av = (
                        [str(v).strip() for v in allowed_vaults if str(v).strip()]
                        if allowed_vaults is not None
                        else None
                    )
                    grp_changed = sub_groups is not None and sub_groups != cur_groups
                    av_changed = sub_av is not None and set(sub_av) != set(cur_av)
                    eff_scopes = (
                        scopes_norm
                        if scopes_norm is not None
                        else list(normalize_token_scopes(r.get("scopes"), default=DEFAULT_FILE_TOKEN_SCOPES))
                    )
                    needs_vaults = any(sc == "kb:context" for sc in eff_scopes)
                    if grp_changed or av_changed:
                        target_groups = sub_groups if sub_groups is not None else cur_groups
                        target_av = sub_av if sub_av is not None else cur_av
                        eff_groups, eff_av = resolve_groups_and_vaults(
                            target_groups,
                            target_av,
                            group_vaults=group_cfg,
                            force_sync=(grp_changed and not av_changed),
                            strict=True,
                        )
                        if not eff_av and needs_vaults:
                            raise ValueError("至少需要指定一个授权知识库")
                        r["groups"] = eff_groups
                        r["allowed_vaults"] = eff_av
                    elif scopes_norm is not None and not cur_av and needs_vaults:
                        raise ValueError("至少需要指定一个授权知识库")
                    if scopes_norm is not None:
                        r["scopes"] = scopes_norm
                    if disabled is not None:
                        r["disabled"] = bool(disabled)
                    if exp_norm is not None:
                        if exp_norm:
                            r["expires_at"] = exp_norm
                        else:
                            r.pop("expires_at", None)
                    if egress_norm is not None:
                        if egress_norm:
                            r["llm_egress_policy"] = egress_norm
                        else:
                            r.pop("llm_egress_policy", None)
                    found = True
                    break
            if found:
                self._save_tokens_doc(doc)
            return found

    def rotate_token(self, token_id: str) -> dict[str, Any]:
        raw_secret = f"wctx_{secrets.token_urlsafe(24)}"
        preview = f"{raw_secret[:9]}…{raw_secret[-4:]}"
        with self._lock:
            doc = self._load_tokens_doc()
            target: dict[str, Any] | None = None
            for i, r in enumerate(doc["tokens"]):
                if not isinstance(r, dict):
                    continue
                rid = str(r.get("id") or f"tok_{i}")
                if rid == token_id:
                    r["id"] = rid
                    r["token_sha256"] = _sha256_hex(raw_secret)
                    r["token_preview"] = preview
                    r["rotated_at"] = _now_iso()
                    target = dict(r)
                    break
            if target is None:
                raise KeyError(f"Unknown token_id '{token_id}'")
            self._save_tokens_doc(doc)
            with file_lock(self.state_lock_file, blocking=True):
                _write_token_secret_locked(self.config_dir, token_id, raw_secret)
        return {
            "token": raw_secret,
            "record": {k: v for k, v in target.items() if k != "token_sha256"},
        }

    def delete_token(self, token_id: str) -> bool:
        with self._lock:
            doc = self._load_tokens_doc()
            before = len(doc["tokens"])
            kept = [
                r for i, r in enumerate(doc["tokens"])
                if isinstance(r, dict) and str(r.get("id") or f"tok_{i}") != token_id
            ]
            if len(kept) == before:
                return False
            doc["tokens"] = kept
            self._save_tokens_doc(doc)
            with file_lock(self.state_lock_file, blocking=True):
                _write_token_secret_locked(self.config_dir, token_id, None)
            return True

    def get_ip_policy(self) -> dict[str, Any]:
        with self._lock:
            return normalize_ip_policy(self._load_tokens_doc().get("ip_policy"))

    def save_ip_policy(
        self,
        *,
        mode: str | None = None,
        allowed_ips: list[str] | None = None,
        blocked_ips: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            doc = self._load_tokens_doc()
            cur = normalize_ip_policy(doc.get("ip_policy"))
            next_raw = {
                "mode": cur["mode"] if mode is None else mode,
                "allowed_ips": cur["allowed_ips"] if allowed_ips is None else allowed_ips,
                "blocked_ips": cur["blocked_ips"] if blocked_ips is None else blocked_ips,
            }
            cleaned = normalize_ip_policy(next_raw, strict=True)
            doc["ip_policy"] = cleaned
            self._save_tokens_doc(doc)
        return cleaned

    def apply_ip_action(self, *, ip: str, action: str) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act == "clear_record":
            norm_ip = normalize_client_ip(ip)
            if not norm_ip:
                raise ValueError("IP 地址不能为空")
            deleted = self.telemetry.delete_ip_client(norm_ip)
            return {"policy": self.get_ip_policy(), "deleted": deleted}

        norm_rule = normalize_ip_rule(ip)
        if act == "block":
            if is_loopback_ip(norm_rule):
                raise ValueError("不能禁止本机回环地址 (127.0.0.1 / ::1)")
            with self._lock:
                doc = self._load_tokens_doc()
                pol = normalize_ip_policy(doc.get("ip_policy"))
                pol["allowed_ips"] = [r for r in pol["allowed_ips"] if r != norm_rule]
                if norm_rule not in pol["blocked_ips"]:
                    pol["blocked_ips"].append(norm_rule)
                doc["ip_policy"] = pol
                self._save_tokens_doc(doc)
            return {"policy": pol}

        if act == "allow":
            with self._lock:
                doc = self._load_tokens_doc()
                pol = normalize_ip_policy(doc.get("ip_policy"))
                pol["blocked_ips"] = [r for r in pol["blocked_ips"] if r != norm_rule]
                if not is_loopback_ip(norm_rule) and norm_rule not in pol["allowed_ips"]:
                    pol["allowed_ips"].append(norm_rule)
                doc["ip_policy"] = pol
                self._save_tokens_doc(doc)
            return {"policy": pol}

        if act == "remove_rule":
            with self._lock:
                doc = self._load_tokens_doc()
                pol = normalize_ip_policy(doc.get("ip_policy"))
                pol["allowed_ips"] = [r for r in pol["allowed_ips"] if r != norm_rule]
                pol["blocked_ips"] = [r for r in pol["blocked_ips"] if r != norm_rule]
                doc["ip_policy"] = pol
                self._save_tokens_doc(doc)
            return {"policy": pol}

        raise ValueError(f"不支持的 IP 操作: {action}")

    def list_ip_access(self, *, current_client_ip: str = "") -> dict[str, Any]:
        policy = self.get_ip_policy()
        rows = self.telemetry.list_ip_clients(limit=200)
        enriched: list[dict[str, Any]] = []
        norm_cur = normalize_client_ip(current_client_ip)
        for row in rows:
            ip_val = row["ip"]
            ip_ok, ip_reason = self.token_registry.check_ip_access(ip_val)
            eff_status = "allowed" if ip_ok else ("blocked" if ip_reason == "blocked" else "pending")
            enriched.append({
                **row,
                "is_loopback": is_loopback_ip(ip_val),
                "is_current": bool(norm_cur and ip_val == norm_cur),
                "effective_status": eff_status,
                "in_allowed_list": ip_val in policy["allowed_ips"],
                "in_blocked_list": ip_val in policy["blocked_ips"],
            })
        return {
            "policy": policy,
            "clients": enriched,
            "current_client_ip": norm_cur,
        }

    def get_group_vaults(self) -> dict[str, list[str]]:
        with self._lock:
            return normalize_group_vaults(self._load_tokens_doc().get("group_vaults"))

    def save_group_vaults(self, group_vaults: dict[str, Any]) -> dict[str, Any]:
        cleaned = normalize_group_vaults(group_vaults, strict=True)

        updated_tokens = 0
        with self._lock:
            doc = self._load_tokens_doc()
            doc["group_vaults"] = cleaned
            acl_doc = doc.get("acl")
            if isinstance(acl_doc, dict) and acl_doc:
                for gname in cleaned:
                    if gname not in acl_doc:
                        acl_doc[gname] = {"allow": ["**"], "deny": []}
            for row in doc.get("tokens") or []:
                if not isinstance(row, dict):
                    continue
                grps = [str(g).strip() for g in (row.get("groups") or []) if str(g).strip()]
                if "all" in grps:
                    # Never silently widen legacy narrowed `all` tokens to ["*"].
                    continue
                locked_groups = [g for g in grps if g in cleaned]
                if not locked_groups:
                    continue
                next_av = _union_group_vaults(cleaned, locked_groups)
                if row.get("allowed_vaults") != next_av:
                    row["allowed_vaults"] = next_av
                    updated_tokens += 1
            self._save_tokens_doc(doc)
        return {"group_vaults": cleaned, "updated_tokens": updated_tokens}

    def get_acl_rules(self) -> dict[str, dict[str, list[str]]]:
        with self._lock:
            return dict(self._load_tokens_doc().get("acl") or {})

    def save_acl_rules(self, acl: dict[str, Any]) -> dict[str, dict[str, list[str]]]:
        cleaned: dict[str, dict[str, list[str]]] = {}
        for role, spec in (acl or {}).items():
            rname = str(role).strip()
            if not rname or rname in {"admin", "all"} or not isinstance(spec, dict):
                continue
            allow = [str(x).strip() for x in (spec.get("allow") or []) if str(x).strip()]
            deny = [str(x).strip() for x in (spec.get("deny") or []) if str(x).strip()]
            cleaned[rname] = {"allow": allow, "deny": deny}
        with self._lock:
            doc = self._load_tokens_doc()
            if cleaned:
                existing_acl = doc.get("acl") if isinstance(doc.get("acl"), dict) else {}
                for gname in normalize_group_vaults(doc.get("group_vaults")):
                    if gname not in cleaned:
                        prev_rule = existing_acl.get(gname)
                        if isinstance(prev_rule, dict):
                            cleaned[gname] = {
                                "allow": [str(x).strip() for x in (prev_rule.get("allow") or []) if str(x).strip()],
                                "deny": [str(x).strip() for x in (prev_rule.get("deny") or []) if str(x).strip()],
                            }
                        else:
                            cleaned[gname] = {"allow": ["**"], "deny": []}
            doc["acl"] = cleaned
            self._save_tokens_doc(doc)
        return cleaned

    def simulate_acl(self, *, token_id: str, vault_id: str) -> dict[str, Any]:
        tokens = self.list_tokens_public()
        tok = next((t for t in tokens if t["id"] == token_id), None)
        if tok is None:
            raise ValueError(f"Unknown token_id '{token_id}'")
        principal = Principal(
            uid=tok["uid"],
            groups=tuple(tok["groups"]),
            allowed_vaults=tuple(tok["allowed_vaults"]),
        )
        if tok["disabled"]:
            return {
                "vault_allowed": False,
                "reason": "该令牌当前处于「已禁用」状态，网关会直接拒绝 (401)",
                "allowed_sources": [],
                "denied_sources": [],
                "allowed_wiki": [],
                "denied_wiki": [],
            }
        if tok.get("expired"):
            return {
                "vault_allowed": False,
                "reason": "该令牌已过期，网关会直接拒绝 (401)",
                "allowed_sources": [],
                "denied_sources": [],
                "allowed_wiki": [],
                "denied_wiki": [],
            }
        if not principal.can_access_vault(vault_id):
            return {
                "vault_allowed": False,
                "reason": f"该令牌未授权访问知识库 '{vault_id}'（网关将拦截并返回 403 Forbidden）",
                "allowed_sources": [],
                "denied_sources": [],
                "allowed_wiki": [],
                "denied_wiki": [],
            }

        vpath = self.get_vault_path(vault_id)
        svc = self.gateway.services.get(vault_id) or self.gateway.upsert_vault(vault_id, vpath)
        vcfg = VaultConfig.load(vpath)
        merged_rules = dict(vcfg.acl_rules)
        merged_rules.update(self.get_acl_rules())
        pol = PrefixACLPolicy(merged_rules) if merged_rules else AllowAllPolicy()

        snap = svc._get_snapshot()
        allowed_srcs: list[str] = []
        denied_srcs: list[str] = []
        for d in snap.docs:
            src = str(d.get("source") or "")
            if not src:
                continue
            if pol.can_access_source(principal, src):
                allowed_srcs.append(src)
            else:
                denied_srcs.append(src)

        seen_wiki: dict[str, list[str]] = {}
        gen_dir = snap.index._resolve_generation_dir()
        wiki_jsonl = gen_dir / "wiki_sections.jsonl"
        if wiki_jsonl.is_file():
            with wiki_jsonl.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    w = json.loads(line)
                    ws = str(w.get("source") or "")
                    if ws and ws not in seen_wiki:
                        seen_wiki[ws] = list(w.get("sources") or [])

        allowed_wiki: list[str] = []
        denied_wiki: list[str] = []
        for ws, refs in sorted(seen_wiki.items()):
            if pol.can_access_wiki(principal, ws, refs):
                allowed_wiki.append(ws)
            else:
                denied_wiki.append(ws)

        return {
            "vault_allowed": True,
            "reason": "知识库级访问通过；以下为目录前缀 ACL 及 Wiki 溯源继承模拟结果",
            "principal": {"uid": principal.uid, "groups": list(principal.groups), "allowed_vaults": list(principal.allowed_vaults)},
            "allowed_sources_count": len(allowed_srcs),
            "denied_sources_count": len(denied_srcs),
            "allowed_sources": allowed_srcs[:80],
            "denied_sources": denied_srcs[:80],
            "allowed_wiki_count": len(allowed_wiki),
            "denied_wiki_count": len(denied_wiki),
            "allowed_wiki": allowed_wiki[:50],
            "denied_wiki": denied_wiki[:50],
        }

    # -- Layer-4 & Global Agent Memory -------------------------------------- #

    @staticmethod
    def _serialize_note_item(n: MemoryNote) -> dict[str, Any]:
        return {
            "note_id": n.note_id,
            "kind": n.kind,
            "scope": n.scope,
            "project": n.project,
            "agent": n.agent,
            "status": n.status,
            "pinned": n.pinned,
            "importance": n.importance,
            "author": n.author,
            "created_at": to_shanghai_iso(n.created_at),
            "updated_at": to_shanghai_iso(n.updated_at or n.created_at),
            "expires_at": to_shanghai_iso(n.expires_at),
            "supersedes": n.supersedes,
            "superseded_by": n.superseded_by,
            "consolidated_into": n.consolidated_into,
            "why": n.why,
            "triggers": list(n.triggers),
            "entities": list(n.entities),
            "related_sources": list(n.related_sources),
            "tags": list(n.tags),
            "text": n.text,
            "access_count": n.access_count,
            "proof_count": int(getattr(n, "proof_count", 1) or 1),
            "evolution": list(getattr(n, "evolution", ()) or ()),
            "occurred_start": str(getattr(n, "occurred_start", "") or ""),
            "occurred_end": str(getattr(n, "occurred_end", "") or ""),
            "file": str(n.file_path),
        }

    def _memory_engine_for(self, vault_id: str) -> tuple[MemoryEngine, str, str]:
        if vault_id in {"__global__", "global", "wiki-memory"}:
            eng = self._global_memory_engine()
            return eng, "个人全局与项目记忆", str(eng.root_dir)
        vpath = self.get_vault_path(vault_id)
        store = MemoryStore(vpath, scrub_fn=scrub_secrets)
        return store.engine, store.cfg.name, str(store.cfg.notes_root)

    def list_memories(
        self,
        vault_id: str,
        *,
        status: str = "all",
        kind: str = "all",
        scope: str = "all",
        query: str = "",
        sort: str = "default",
        as_of: str = "",
        time_from: str = "",
        time_to: str = "",
    ) -> dict[str, Any]:
        eng, vname, notes_dir = self._memory_engine_for(vault_id)
        as_of_s = (as_of or "").strip()
        tf_s = (time_from or "").strip()
        tt_s = (time_to or "").strip()
        filtered: list[dict[str, Any]] = []
        if as_of_s or tf_s or tt_s:
            sc_arg = "vault" if eng.flat_layout else ("all" if scope in {"", "all"} else scope)
            kd_arg = None if kind in {"", "all"} else kind
            inc_hist = status in {"", "all", "superseded", "consolidated", "archived"}
            hits = eng.recall(
                query.strip(),
                scope=sc_arg,
                kind=kd_arg,
                include_history=inc_hist,
                include_dormant=True,
                as_of=as_of_s,
                time_from=tf_s,
                time_to=tt_s,
                limit=50,
                record_access=False,
            )
            notes_t = [n for n, _sc in hits]
            if status in {"superseded", "consolidated", "archived"}:
                notes_t = [n for n in notes_t if n.status == status]
            sort_mode = (sort or "default").strip().lower()
            if not query.strip() and sort_mode in {"updated_desc", "time_desc", "updated_asc", "time_asc", "created_desc", "created_asc"}:
                rev = sort_mode.endswith("_desc")
                if sort_mode.startswith("created_"):
                    notes_t.sort(
                        key=lambda x: (parse_iso_epoch(x.created_at), parse_iso_epoch(x.updated_at or x.created_at), x.note_id),
                        reverse=rev,
                    )
                else:
                    notes_t.sort(
                        key=lambda x: (parse_iso_epoch(x.updated_at or x.created_at), parse_iso_epoch(x.created_at), x.note_id),
                        reverse=rev,
                    )
            filtered = [self._serialize_note_item(n) for n in notes_t]
        else:
            st_arg = None if status in {"", "all"} else status
            sc_arg = None if scope in {"", "all"} else scope
            notes = eng.list_notes(status=st_arg, scope=sc_arg, include_expired=True, sort=sort)
            q_low = query.strip().lower()
            for n in notes:
                if kind not in {"", "all"} and n.kind != kind:
                    continue
                if q_low:
                    hay = (
                        f"{n.note_id} {n.text} {n.why} {n.project} "
                        f"{' '.join(n.triggers)} {' '.join(n.entities)} "
                        f"{' '.join(n.tags)} {' '.join(n.related_sources)}"
                    ).lower()
                    if q_low not in hay:
                        continue
                filtered.append(self._serialize_note_item(n))

        counts = {"active": 0, "superseded": 0, "consolidated": 0, "archived": 0, "errata": 0, "pinned": 0}
        for n in eng.list_notes(status=None, include_expired=True):
            if n.status in counts:
                counts[n.status] += 1
            if n.kind == "errata" and n.status == "active":
                counts["errata"] += 1
            if n.pinned and n.status == "active":
                counts["pinned"] += 1

        return {
            "vault_id": vault_id,
            "vault_name": vname,
            "notes_dir": notes_dir,
            "counts": counts,
            "notes": filtered,
            "items": filtered,
        }

    def create_memory(
        self,
        vault_id: str,
        *,
        text: str,
        kind: str = "insight",
        scope: str | None = None,
        project: str = "",
        related_sources: list[str] | None = None,
        tags: list[str] | None = None,
        triggers: list[str] | None = None,
        entities: list[str] | None = None,
        why: str = "",
        pinned: bool | None = None,
        expires_at: str = "",
        occurred_start: str = "",
        occurred_end: str = "",
        supersedes: str = "",
        auto_supersede: bool = True,
        author: str = "console",
    ) -> dict[str, Any]:
        eng, _, _ = self._memory_engine_for(vault_id)
        proj_key = ""
        proj_path = ""
        if not eng.flat_layout and project.strip():
            pk, _, _ = resolve_project_key(project.strip())
            proj_key = pk or project.strip()
            proj_path = resolve_project_local_path(project.strip())
        note, meta = eng.save(
            text,
            kind=kind,
            scope=scope,
            project=proj_key,
            project_path=proj_path,
            related_sources=related_sources or [],
            tags=tags or [],
            triggers=triggers or [],
            entities=entities or [],
            why=why,
            pinned=pinned,
            expires_at=expires_at,
            occurred_start=occurred_start,
            occurred_end=occurred_end,
            supersedes=supersedes,
            auto_supersede=auto_supersede,
            author=author or "console",
        )
        out = self._serialize_note_item(note)
        out["action"] = meta.get("action", "created")
        if meta.get("auto_superseded_id"):
            out["auto_superseded_id"] = meta["auto_superseded_id"]
            out["auto_supersede_reason"] = meta.get("auto_supersede_reason", "")
        if meta.get("similar_existing"):
            out["similar_existing"] = meta["similar_existing"]
        if meta.get("conflict_ids"):
            out["conflict_ids"] = meta["conflict_ids"]
        if meta.get("blocked_reasons"):
            out["blocked_reasons"] = meta["blocked_reasons"]
        return out

    def update_memory(
        self,
        vault_id: str,
        note_id: str,
        *,
        text: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        scope: str | None = None,
        project: str | None = None,
        related_sources: list[str] | None = None,
        tags: list[str] | None = None,
        triggers: list[str] | None = None,
        entities: list[str] | None = None,
        why: str | None = None,
        pinned: bool | None = None,
        expires_at: str | None = None,
        occurred_start: str | None = None,
        occurred_end: str | None = None,
    ) -> dict[str, Any]:
        eng, _, _ = self._memory_engine_for(vault_id)
        proj_val = project
        if not eng.flat_layout and project is not None and project.strip():
            pk, _, _ = resolve_project_key(project.strip())
            proj_val = pk or project.strip()
        updated = eng.update_note(
            note_id,
            text=text,
            kind=kind,
            status=status,
            scope=scope,
            project=proj_val,
            related_sources=related_sources,
            tags=tags,
            triggers=triggers,
            entities=entities,
            why=why,
            pinned=pinned,
            expires_at=expires_at,
            occurred_start=occurred_start,
            occurred_end=occurred_end,
        )
        if updated is None:
            raise KeyError(f"Memory note '{note_id}' not found")
        return self._serialize_note_item(updated)

    def delete_memory(self, vault_id: str, note_id: str) -> bool:
        eng, _, _ = self._memory_engine_for(vault_id)
        return eng.delete_note(note_id)

    def import_memories(self, vault_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        eng, _, _ = self._memory_engine_for(vault_id)
        created = eng.import_json_items(items, default_author="console-import")
        return {"imported_count": len(created), "note_ids": created}

    def lint_memories(self, vault_id: str, *, apply_expire: bool = True) -> dict[str, Any]:
        eng, vname, _ = self._memory_engine_for(vault_id)
        rep = eng.lint_memory(apply_expire=apply_expire)
        rep["vault_id"] = vault_id
        rep["vault_name"] = vname
        return rep

    def get_global_memory_core(self) -> dict[str, Any]:
        eng = self._global_memory_engine()
        core_md = eng.read_core_markdown()
        active = eng.list_notes(status="active")
        return {
            "memory_mcp_enabled": self.get_memory_mcp_enabled(),
            "client_mcp_topology": self.get_client_mcp_topology(),
            "memory_root": str(eng.root_dir),
            "active_count": len(active),
            "core_markdown": core_md,
        }

    def list_memory_projects(self, *, dormant_days: int = 90) -> dict[str, Any]:
        eng = self._global_memory_engine()
        rows = eng.list_projects(dormant_days=dormant_days)
        return {"count": len(rows), "projects": rows}

    def set_memory_project_status(self, project: str, status: str, *, reason: str = "") -> dict[str, Any]:
        eng = self._global_memory_engine()
        return eng.set_project_status(project, status, reason=reason)

    def list_memory_conflicts(
        self,
        vault_id: str = "__global__",
        *,
        status: str = "open",
        project: str = "",
    ) -> dict[str, Any]:
        eng, _, _ = self._memory_engine_for(vault_id or "__global__")
        rows = eng.list_conflicts(status=status, project=project)
        return {"vault_id": vault_id or "__global__", "count": len(rows), "conflicts": rows}

    def resolve_memory_conflict(
        self,
        vault_id: str,
        conflict_id: str,
        decision: str,
        *,
        reason: str = "",
    ) -> dict[str, Any]:
        eng, _, _ = self._memory_engine_for(vault_id or "__global__")
        return eng.resolve_conflict(conflict_id, decision, reason=reason)

    def get_memory_portrait(self) -> dict[str, Any]:
        eng = self._global_memory_engine()
        portrait_p = eng.root_dir / "PORTRAIT.md"
        state_p = eng.root_dir / ".index" / "portrait_state.json"
        exists = portrait_p.is_file()
        content = ""
        if exists:
            try:
                content = portrait_p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                content = ""
        manifest_obj: dict[str, Any] | None = None
        if state_p.is_file():
            try:
                loaded = json.loads(state_p.read_text(encoding="utf-8", errors="replace"))
                if isinstance(loaded, dict):
                    manifest_obj = loaded
            except (OSError, ValueError):
                manifest_obj = None
        summary = read_portrait_summary(eng.root_dir) if exists else ""
        updated_at = ""
        if content:
            m_lu = re.search(r">\s*Last updated:\s*([^|\n]+)", content)
            if m_lu:
                raw_lu = m_lu.group(1).strip()
                updated_at = to_shanghai_iso(raw_lu) or raw_lu
        if not updated_at and isinstance(manifest_obj, dict):
            raw_le = str(manifest_obj.get("last_evaluated_at") or "").strip()
            if raw_le:
                updated_at = to_shanghai_iso(raw_le) or raw_le
        return {
            "exists": exists,
            "path": str(portrait_p),
            "content": content,
            "summary": summary,
            "updated_at": updated_at,
            "manifest": manifest_obj,
        }

    def generate_memory_portrait(
        self,
        *,
        force: bool = False,
        dry_run: bool = False,
        no_llm: bool = False,
    ) -> dict[str, Any]:
        eng = self._global_memory_engine()
        use_llm = not bool(no_llm)
        llm_kwargs: dict[str, Any] = {}
        eff_use_llm = False
        if use_llm:
            rt = self._resolve_llm_runtime()
            if rt.get("ready"):
                eff_use_llm = True
                llm_kwargs = {
                    "model": rt["model"],
                    "base_url": rt["base_url"],
                    "api_key": rt.get("api_key") or "",
                    "protocol": rt["protocol"],
                    "disable_thinking": bool(rt.get("disable_thinking")),
                    "max_tokens": min(2048, int(rt.get("max_tokens") or 1024)),
                }
        rep = generate_portrait(
            eng,
            config_dir=self.config_dir,
            dry_run=dry_run,
            use_llm=eff_use_llm,
            force=force,
            **llm_kwargs,
        )
        fresh = self.get_memory_portrait()
        if dry_run:
            return {
                **fresh,
                **rep,
                "exists": fresh["exists"],
                "path": fresh["path"],
                "content": fresh["content"],
                "updated_at": fresh["updated_at"],
                "manifest": fresh["manifest"],
            }
        return {**rep, **fresh}

    def dream_memories(
        self,
        vault_id: str,
        *,
        dry_run: bool = False,
        scope: str | None = None,
        project: str | None = None,
    ) -> dict[str, Any]:
        rt = self._resolve_llm_runtime()
        if not rt.get("ready"):
            raise ValueError("尚未配置整理大模型（请先在「整理模型设置」中配置 API Key 与模型）")
        eng, vname, _ = self._memory_engine_for(vault_id)
        if eng.flat_layout and eng.cfg is not None:
            assert_vault_llm_allowed(eng.cfg, rt["base_url"], vault_id=vault_id, config_dir=self.config_dir)
        rep = dream_memory(
            eng,
            model=rt["model"],
            base_url=rt["base_url"],
            api_key=rt.get("api_key") or "",
            protocol=rt["protocol"],
            disable_thinking=bool(rt.get("disable_thinking")),
            max_tokens=int(rt.get("max_tokens") or 4096),
            config_dir=self.config_dir,
            scope=scope,
            project=project,
            dry_run=dry_run,
            vault_id=vault_id,
        )
        rep["vault_id"] = vault_id
        rep["vault_name"] = vname
        return rep

    def autofill_memory(
        self,
        vault_id: str,
        *,
        text: str,
        scope: str = "",
        project: str = "",
        existing_kind: str = "",
    ) -> dict[str, Any]:
        rt = self._resolve_llm_runtime()
        if not rt.get("ready"):
            raise ValueError("尚未配置整理大模型（请先在「整理模型设置」中配置 API Key 与模型）")
        is_global = vault_id in {"__global__", "global", "wiki-memory", ""}
        if not is_global:
            eng, _, _ = self._memory_engine_for(vault_id)
            if eng.cfg is not None:
                assert_vault_llm_allowed(eng.cfg, rt["base_url"], vault_id=vault_id, config_dir=self.config_dir)
        else:
            if load_privacy_policy(config_dir=self.config_dir).get("incognito_active"):
                raise PermissionError("隐私模式已开启，已阻止调用外部大模型自动补全记忆")
            if project:
                pk, _, _ = resolve_project_key(project)
                if is_project_private(pk or project, config_dir=self.config_dir, project_path=project):
                    raise PermissionError(f"项目 '{project}' 已标记为隐私项目，已阻止调用大模型自动补全")
        return draft_memory_fields(
            text,
            is_global=is_global,
            scope=scope,
            project=project,
            existing_kind=existing_kind,
            model=rt["model"],
            base_url=rt["base_url"],
            api_key=rt.get("api_key") or "",
            protocol=rt["protocol"],
            disable_thinking=bool(rt.get("disable_thinking")),
            max_tokens=min(1024, int(rt.get("max_tokens") or 1024)),
            config_dir=self.config_dir,
            scrub_fn=scrub_secrets,
        )

    def enrich_memory(
        self,
        vault_id: str,
        note_id: str,
        *,
        auto_kind: bool = True,
        auto_pinned: bool = True,
        overwrite_existing: bool = False,
    ) -> dict[str, Any]:
        rt = self._resolve_llm_runtime()
        if not rt.get("ready"):
            raise ValueError("尚未配置整理大模型（请先在「整理模型设置」中配置 API Key 与模型）")
        eng, _, _ = self._memory_engine_for(vault_id)
        if eng.flat_layout and eng.cfg is not None:
            assert_vault_llm_allowed(eng.cfg, rt["base_url"], vault_id=vault_id, config_dir=self.config_dir)
        res = enrich_memory_note(
            eng,
            note_id,
            auto_kind=auto_kind,
            auto_pinned=auto_pinned,
            overwrite_existing=overwrite_existing,
            model=rt["model"],
            base_url=rt["base_url"],
            api_key=rt.get("api_key") or "",
            protocol=rt["protocol"],
            disable_thinking=bool(rt.get("disable_thinking")),
            max_tokens=min(1024, int(rt.get("max_tokens") or 1024)),
            config_dir=self.config_dir,
            vault_id=vault_id,
        )
        out = self._serialize_note_item(res["note"])
        out["ai_draft"] = res["draft"]
        return out

    # -- Local Filesystem Browser Helper ------------------------------------ #

    @staticmethod
    def browse_directory(raw_path: str = "") -> dict[str, Any]:
        home = Path.home().resolve()
        target = Path(raw_path).expanduser().resolve() if raw_path.strip() else home
        if not target.exists() or not target.is_dir():
            target = home

        dirs: list[dict[str, Any]] = []
        doc_count = 0
        try:
            for item in sorted(target.iterdir(), key=lambda p: p.name.lower()):
                if item.name.startswith("."):
                    continue
                if item.is_dir():
                    is_vault = (
                        (item / "vault.json").is_file()
                        or (item / "史料").is_dir()
                        or (item / "sources").is_dir()
                    )
                    dirs.append({
                        "name": item.name,
                        "path": str(item),
                        "is_vault": is_vault,
                    })
                elif item.is_file():
                    doc_count += 1
        except PermissionError:
            pass

        shortcuts = []
        for label, cand in (
            ("主目录 (~)", home),
            ("文稿 (Documents)", home / "Documents"),
            ("桌面 (Desktop)", home / "Desktop"),
            ("Obsidian 知识库", home / "Documents" / "obsidian知识库"),
            ("工作区 (Workspace)", Path.cwd().resolve()),
        ):
            if cand.is_dir():
                shortcuts.append({"label": label, "path": str(cand)})

        parent = str(target.parent) if target.parent != target else ""
        return {
            "current": str(target),
            "parent": parent,
            "file_count_here": doc_count,
            "directories": dirs[:250],
            "shortcuts": shortcuts,
        }


_SESSION_COOKIE_NAME = "wctx_console_session"
_SESSION_TTL_SECONDS = 7 * 86400

_AUTH_LOGO_SVG = """<svg viewBox="0 0 28 28" width="28" height="28" aria-hidden="true" style="flex:0 0 28px">
  <rect width="28" height="28" rx="7" fill="#1A56DB"/>
  <path d="M7.5 10.5l3.2 8 3.3-5.8 3.3 5.8 3.2-8" fill="none" stroke="#fff" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>
</svg>"""

_AUTH_PAGE_CSS = """
  :root {
    color-scheme: light dark;
    --bg: #EEF0F4;
    --surface: #FFFFFF;
    --subtle: #F7F9FC;
    --border: #DFE3EC;
    --border-strong: #CBD2E0;
    --ink: #14171F;
    --ink-2: #475061;
    --ink-3: #687082;
    --accent: #1A56DB;
    --accent-hover: #1648B8;
    --accent-soft: #E8F0FE;
    --err-bg: #FEF2F2;
    --err-border: #FECACA;
    --err-ink: #DC2626;
    --info-bg: #EFF6FF;
    --info-border: #BFDBFE;
    --info-ink: #1E40AF;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #0C0F16;
      --surface: #151B26;
      --subtle: #1B2230;
      --border: #252F42;
      --border-strong: #333F56;
      --ink: #F1F5F9;
      --ink-2: #B8C3D6;
      --ink-3: #8491A8;
      --accent: #3B82F6;
      --accent-hover: #2563EB;
      --accent-soft: rgba(59, 130, 246, 0.18);
      --err-bg: rgba(127, 29, 29, 0.28);
      --err-border: #7F1D1D;
      --err-ink: #FCA5A5;
      --info-bg: rgba(30, 58, 138, 0.28);
      --info-border: #1E40AF;
      --info-ink: #BFDBFE;
    }
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    min-height: 100vh;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 20px;
    background: var(--bg);
    color: var(--ink);
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
    line-height: 1.5;
  }
  .card {
    width: 100%;
    max-width: 420px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 28px 28px 24px;
    box-shadow: 0 18px 40px rgba(15, 23, 42, 0.10);
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 10px;
    margin-bottom: 10px;
  }
  .brand-name { font-size: 15px; font-weight: 700; letter-spacing: -0.01em; }
  .brand-sub { font-size: 12px; color: var(--ink-3); }
  h1 { margin: 8px 0 6px; font-size: 19px; font-weight: 700; }
  .desc { margin: 0 0 18px; color: var(--ink-2); font-size: 13px; }
  .field { margin-bottom: 14px; }
  label { display: block; font-size: 13px; font-weight: 600; color: var(--ink); margin-bottom: 6px; }
  .input-wrap { position: relative; display: flex; align-items: center; }
  input[type="text"], input[type="password"] {
    width: 100%;
    padding: 10px 12px;
    min-height: 42px;
    border: 1px solid var(--border-strong);
    border-radius: 9px;
    background: var(--surface);
    color: var(--ink);
    font-size: 14px;
    outline: none;
    transition: border-color .15s, box-shadow .15s;
  }
  input[readonly] { background: var(--subtle); color: var(--ink-2); cursor: default; }
  input.has-toggle { padding-right: 44px; }
  input.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 13px; }
  input:focus-visible {
    border-color: var(--accent);
    box-shadow: 0 0 0 3px var(--accent-soft);
  }
  .pwd-toggle {
    position: absolute;
    right: 4px;
    top: 50%;
    transform: translateY(-50%);
    width: 34px;
    height: 34px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    border: none;
    background: transparent;
    color: var(--ink-3);
    border-radius: 7px;
    cursor: pointer;
    padding: 0;
  }
  .pwd-toggle:hover { color: var(--ink); background: var(--subtle); }
  .pwd-toggle:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
  .hint { margin-top: 5px; font-size: 12px; color: var(--ink-3); }
  .btn-primary {
    width: 100%;
    min-height: 42px;
    margin-top: 6px;
    padding: 10px 14px;
    background: var(--accent);
    color: #fff;
    border: none;
    border-radius: 9px;
    font-size: 14px;
    font-weight: 600;
    cursor: pointer;
    transition: background .15s, opacity .15s;
  }
  .btn-primary:hover { background: var(--accent-hover); }
  .btn-primary:disabled { opacity: 0.65; cursor: not-allowed; }
  .btn-secondary {
    width: 100%;
    min-height: 38px;
    margin-top: 8px;
    padding: 8px 12px;
    background: var(--subtle);
    color: var(--ink);
    border: 1px solid var(--border-strong);
    border-radius: 9px;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
  }
  .btn-secondary:hover { border-color: var(--accent); color: var(--accent); }
  .link-btn {
    margin-top: 14px;
    width: 100%;
    border: none;
    background: transparent;
    color: var(--ink-3);
    font-size: 13px;
    cursor: pointer;
    padding: 6px;
  }
  .link-btn:hover { color: var(--ink); text-decoration: underline; }
  .err {
    margin-bottom: 14px;
    padding: 10px 12px;
    border-radius: 9px;
    background: var(--err-bg);
    color: var(--err-ink);
    border: 1px solid var(--err-border);
    font-size: 13px;
  }
  .info {
    margin-bottom: 14px;
    padding: 10px 12px;
    border-radius: 9px;
    background: var(--info-bg);
    color: var(--info-ink);
    border: 1px solid var(--info-border);
    font-size: 12.5px;
    line-height: 1.55;
  }
  details.alt-login {
    margin-top: 18px;
    padding-top: 14px;
    border-top: 1px solid var(--border);
  }
  details.alt-login summary {
    cursor: pointer;
    font-size: 12.5px;
    color: var(--ink-3);
    list-style: none;
    display: flex;
    align-items: center;
    justify-content: space-between;
    user-select: none;
  }
  details.alt-login summary::-webkit-details-marker { display: none; }
  details.alt-login summary:hover { color: var(--ink); }
  details.alt-login[open] summary { margin-bottom: 12px; color: var(--ink-2); }
  .tip {
    margin-top: 12px;
    font-size: 12px;
    color: var(--ink-3);
    line-height: 1.6;
  }
  code {
    background: var(--subtle);
    border: 1px solid var(--border);
    padding: 1px 5px;
    border-radius: 4px;
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-size: 12px;
  }
"""

_AUTH_EYE_SVG = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/></svg>'

_AUTH_PAGE_SCRIPT = """<script>
(function(){
  document.querySelectorAll('.pwd-toggle').forEach(function(btn){
    btn.addEventListener('click', function(){
      var id = btn.getAttribute('data-target');
      var inp = id ? document.getElementById(id) : null;
      if (!inp) return;
      var show = inp.type === 'password';
      inp.type = show ? 'text' : 'password';
      btn.setAttribute('aria-pressed', show ? 'true' : 'false');
      btn.setAttribute('aria-label', show ? '隐藏密码' : '显示密码');
      inp.focus();
    });
  });
  document.querySelectorAll('form[data-guard-submit]').forEach(function(form){
    form.addEventListener('submit', function(){
      var btn = form.querySelector('button[type="submit"]');
      if (btn) {
        btn.disabled = true;
        btn.dataset.origText = btn.textContent || '';
        btn.textContent = btn.getAttribute('data-busy') || '处理中…';
      }
    });
  });
})();
</script>"""


def _render_remote_login_html(
    error_msg: str = "",
    *,
    show_default_hint: bool = False,
    prefill_username: str = "root",
) -> str:
    err_block = (
        f'<div class="err" role="alert" aria-live="polite">{_html.escape(error_msg)}</div>'
        if error_msg
        else ""
    )
    hint_block = (
        '<div class="info">初始管理员账号：<code>root</code>，初始密码：<code>1234</code>。'
        "首次登录后请按提示修改密码。</div>"
        if show_default_hint
        else ""
    )
    safe_user = _html.escape(prefill_username or "root")
    return (
        '<!DOCTYPE html>\n<html lang="zh-CN">\n<head>\n'
        '<meta charset="utf-8" />\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1" />\n'
        '<title>登录 · wiki-context 知识库控制台</title>\n'
        f'<style>{_AUTH_PAGE_CSS}</style>\n'
        '</head>\n<body>\n'
        '<main class="card">\n'
        '  <div class="brand">'
        f'{_AUTH_LOGO_SVG}'
        '<div><div class="brand-name">wiki-context</div>'
        '<div class="brand-sub">知识库 Web 控制台</div></div></div>\n'
        '  <h1>管理员登录</h1>\n'
        '  <p class="desc">请输入账号和密码登录管理控制台，登录后 30 天内免重复验证。</p>\n'
        f'  {hint_block}\n'
        f'  {err_block}\n'
        '  <form method="POST" action="/auth/login" data-guard-submit="1">\n'
        '    <div class="field">\n'
        '      <label for="username">用户名</label>\n'
        f'      <input id="username" name="username" type="text" value="{safe_user}" '
        'autocomplete="username" autocorrect="off" autocapitalize="none" spellcheck="false" '
        'enterkeyhint="next" required />\n'
        '    </div>\n'
        '    <div class="field">\n'
        '      <label for="password">密码</label>\n'
        '      <div class="input-wrap">\n'
        '        <input id="password" name="password" type="password" class="has-toggle" '
        'placeholder="请输入密码" autocomplete="current-password" enterkeyhint="done" required autofocus />\n'
        f'        <button type="button" class="pwd-toggle" data-target="password" aria-pressed="false" aria-label="显示密码">{_AUTH_EYE_SVG}</button>\n'
        '      </div>\n'
        '    </div>\n'
        '    <button type="submit" class="btn-primary" data-busy="正在登录…">登录控制台</button>\n'
        '  </form>\n'
        '  <details class="alt-login">\n'
        '    <summary><span>使用管理员令牌登录 / 忘记密码</span><span aria-hidden="true">▾</span></summary>\n'
        '    <form method="POST" action="/auth/login" data-guard-submit="1">\n'
        '      <div class="field">\n'
        '        <label for="tok">管理员令牌 (Bearer Token)</label>\n'
        '        <input id="tok" name="token" type="password" class="mono" placeholder="wctx_..." autocomplete="off" required />\n'
        '      </div>\n'
        '      <button type="submit" class="btn-secondary" data-busy="正在验证…">使用令牌登录</button>\n'
        '    </form>\n'
        '    <div class="tip">忘记密码时可在服务器 SSH 执行：<br/>'
        '      <code>wctx admin reset-password</code></div>\n'
        '  </details>\n'
        '</main>\n'
        f'{_AUTH_PAGE_SCRIPT}\n'
        '</body>\n</html>'
    )


def _render_force_password_change_html(
    *,
    username: str,
    form_csrf: str,
    error_msg: str = "",
) -> str:
    err_block = (
        f'<div class="err" role="alert" aria-live="polite">{_html.escape(error_msg)}</div>'
        if error_msg
        else ""
    )
    safe_user = _html.escape(username or "root")
    safe_csrf = _html.escape(form_csrf)
    return (
        '<!DOCTYPE html>\n<html lang="zh-CN">\n<head>\n'
        '<meta charset="utf-8" />\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1" />\n'
        '<title>修改初始密码 · wiki-context 知识库控制台</title>\n'
        f'<style>{_AUTH_PAGE_CSS}</style>\n'
        '</head>\n<body>\n'
        '<main class="card">\n'
        '  <div class="brand">'
        f'{_AUTH_LOGO_SVG}'
        '<div><div class="brand-name">wiki-context</div>'
        '<div class="brand-sub">首次登录安全设置</div></div></div>\n'
        '  <h1>首次登录 · 修改管理员密码</h1>\n'
        '  <p class="desc">为了保障控制台安全，使用默认密码登录后必须先设置新密码，修改完成即可进入控制台。</p>\n'
        f'  {err_block}\n'
        '  <form method="POST" action="/auth/change-password" data-guard-submit="1">\n'
        f'    <input type="hidden" name="form_csrf" value="{safe_csrf}" />\n'
        '    <div class="field">\n'
        '      <label for="chg-user">用户名</label>\n'
        f'      <input id="chg-user" name="username" type="text" value="{safe_user}" readonly autocomplete="username" />\n'
        '    </div>\n'
        '    <div class="field">\n'
        '      <label for="current_password">当前密码</label>\n'
        '      <div class="input-wrap">\n'
        '        <input id="current_password" name="current_password" type="password" class="has-toggle" '
        'placeholder="请输入当前密码" autocomplete="current-password" enterkeyhint="next" required autofocus />\n'
        f'        <button type="button" class="pwd-toggle" data-target="current_password" aria-pressed="false" aria-label="显示密码">{_AUTH_EYE_SVG}</button>\n'
        '      </div>\n'
        '    </div>\n'
        '    <div class="field">\n'
        '      <label for="new_password">新密码</label>\n'
        '      <div class="input-wrap">\n'
        '        <input id="new_password" name="new_password" type="password" class="has-toggle" '
        'minlength="6" maxlength="128" placeholder="请输入至少 6 位新密码" autocomplete="new-password" '
        'aria-describedby="new-pwd-help" enterkeyhint="next" required />\n'
        f'        <button type="button" class="pwd-toggle" data-target="new_password" aria-pressed="false" aria-label="显示密码">{_AUTH_EYE_SVG}</button>\n'
        '      </div>\n'
        '      <div id="new-pwd-help" class="hint">至少 6 位，且不能与初始密码 1234 相同。</div>\n'
        '    </div>\n'
        '    <div class="field">\n'
        '      <label for="confirm_password">确认新密码</label>\n'
        '      <div class="input-wrap">\n'
        '        <input id="confirm_password" name="confirm_password" type="password" class="has-toggle" '
        'minlength="6" maxlength="128" placeholder="再次输入新密码" autocomplete="new-password" '
        'enterkeyhint="done" required />\n'
        f'        <button type="button" class="pwd-toggle" data-target="confirm_password" aria-pressed="false" aria-label="显示密码">{_AUTH_EYE_SVG}</button>\n'
        '      </div>\n'
        '    </div>\n'
        '    <button type="submit" class="btn-primary" data-busy="正在保存…">保存新密码并进入控制台</button>\n'
        '  </form>\n'
        '  <form method="POST" action="/auth/logout">\n'
        '    <button type="submit" class="link-btn">退出登录</button>\n'
        '  </form>\n'
        '</main>\n'
        f'{_AUTH_PAGE_SCRIPT}\n'
        '</body>\n</html>'
    )


def create_console_server(
    state: ConsoleState,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    allow_remote_admin: bool = False,
    admin_token: str | None = None,
    shutdown_event: threading.Event | None = None,
    require_remote_token: bool = True,
    updater: WebUpdateManager | None = None,
) -> _HighBacklogHTTPServer:
    if not allow_remote_admin and not _is_loopback_host(host):
        raise ValueError(
            f"Refusing to bind admin Control Console to non-loopback host '{host}' without --allow-remote-admin"
        )

    csrf_token = secrets.token_urlsafe(24)
    eff_admin_token = (admin_token if admin_token is not None else os.environ.get("WCTX_ADMIN_TOKEN") or "").strip()
    stop_evt = shutdown_event or threading.Event()
    session_lock = threading.Lock()
    # session_id -> (token_sha256, expire_monotonic)
    admin_sessions: dict[str, tuple[str, float]] = {}
    login_limiter = LoginRateLimiter()

    def _verify_admin_token(raw_tok: str) -> str | None:
        clean = (raw_tok or "").strip()
        if not clean:
            return None
        principal = state.gateway.tokens.authenticate(f"Bearer {clean}")
        if principal is None:
            return None
        if not ({"admin", "all"} & set(principal.groups)):
            return None
        return _sha256_hex(clean)

    def _token_hash_still_active(tok_sha256: str) -> bool:
        try:
            doc = state._load_tokens_doc()
        except Exception:
            return False
        for row in doc.get("tokens") or []:
            if not isinstance(row, dict) or row.get("disabled") is True:
                continue
            if is_token_expired(row.get("expires_at")):
                continue
            row_hash = str(row.get("token_sha256") or "").strip().lower()
            if row_hash.startswith("sha256:"):
                row_hash = row_hash[7:]
            if not row_hash and row.get("token"):
                row_hash = _sha256_hex(str(row["token"]))
            if row_hash and hmac.compare_digest(row_hash, tok_sha256):
                grps = {str(g) for g in (row.get("groups") or ["reader"])}
                return bool(grps & {"admin", "all"})
        return False

    def _mint_session(tok_sha256: str) -> str:
        sid = secrets.token_urlsafe(32)
        now = time.monotonic()
        with session_lock:
            expired = [k for k, (_, exp) in admin_sessions.items() if now >= exp]
            for k in expired:
                admin_sessions.pop(k, None)
            if len(admin_sessions) >= 128:
                oldest = min(admin_sessions, key=lambda k: admin_sessions[k][1])
                admin_sessions.pop(oldest, None)
            admin_sessions[sid] = (tok_sha256, now + _SESSION_TTL_SECONDS)
        return sid

    eff_updater = updater if updater is not None else WebUpdateManager(sidecar=bool(eff_admin_token))
    ui_dist_dir = Path(__file__).resolve().parent / "ui_dist"
    if not ui_dist_dir.is_dir():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            cand_mei = Path(meipass) / "wiki_context" / "ui_dist"
            if cand_mei.is_dir():
                ui_dist_dir = cand_mei

    class ConsoleHTTPHandler(GatewayRoutesMixin, BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        gateway = state.gateway

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _is_allowed_host(self) -> bool:
            if allow_remote_admin:
                return True
            req_host = (self.headers.get("Host") or "").strip().lower()
            if not req_host:
                return True
            actual_port = self.server.server_address[1]  # type: ignore[attr-defined]
            allowed_hosts = {
                f"127.0.0.1:{actual_port}",
                f"localhost:{actual_port}",
                f"[::1]:{actual_port}",
                "127.0.0.1",
                "localhost",
            }
            return req_host in allowed_hosts

        def _cors_origin(self, *, allow_null_for_sidecar: bool = False) -> str:
            origin = (self.headers.get("Origin") or "").strip()
            if not origin:
                return ""
            actual_port = self.server.server_address[1]  # type: ignore[attr-defined]
            allowed_origins = {
                f"http://127.0.0.1:{actual_port}",
                f"http://localhost:{actual_port}",
                "tauri://localhost",
                "http://tauri.localhost",
                "https://tauri.localhost",
            }
            if os.environ.get("WCTX_DEV_ORIGIN") == "1":
                allowed_origins.update({"http://127.0.0.1:5173", "http://localhost:5173"})
            if origin in allowed_origins:
                return origin
            if allow_remote_admin and not _is_loopback_host(host):
                req_host = (self.headers.get("Host") or "").strip().lower()
                if req_host and origin.lower() in {f"http://{req_host}", f"https://{req_host}"}:
                    return origin
            if allow_null_for_sidecar and origin == "null" and eff_admin_token:
                return "null"
            return ""

        def _cors_headers(self) -> dict[str, str]:
            supplied_admin = (self.headers.get("X-WCTX-Admin-Token") or "").strip()
            has_valid_admin = bool(
                eff_admin_token and supplied_admin and hmac.compare_digest(supplied_admin, eff_admin_token)
            )
            req_hdrs = (self.headers.get("Access-Control-Request-Headers") or "").lower()
            is_admin_preflight = self.command == "OPTIONS" and bool(eff_admin_token) and "x-wctx-admin-token" in req_hdrs
            co = self._cors_origin(allow_null_for_sidecar=(has_valid_admin or is_admin_preflight))
            if not co:
                return {}
            return {
                "Access-Control-Allow-Origin": co,
                "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, X-WCTX-CSRF, X-WCTX-Admin-Token, Authorization, Last-Event-ID",
                "Access-Control-Allow-Private-Network": "true",
                "Vary": "Origin",
            }

        def _send_json(self, status: int, payload: dict | list, extra_headers: dict[str, str] | None = None) -> None:
            merged = self._cors_headers()
            if extra_headers:
                merged.update(extra_headers)
            super()._send_json(status, payload, merged or None)

        def _send_empty(self, status: int, extra_headers: dict[str, str] | None = None) -> None:
            merged = self._cors_headers()
            if extra_headers:
                merged.update(extra_headers)
            super()._send_empty(status, merged or None)

        def _is_loopback_client(self) -> bool:
            peer = str((self.client_address or ("",))[0]).strip()
            if peer.startswith("::ffff:"):
                peer = peer[7:]
            if not _is_loopback_host(peer):
                return False
            for hdr_name in ("X-Forwarded-For", "X-Real-IP"):
                fwd = (self.headers.get(hdr_name) or "").split(",", 1)[0].strip()
                if fwd and not _is_loopback_host(fwd):
                    return False
            return True

        def _is_https_request(self) -> bool:
            proto = (self.headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip().lower()
            return proto == "https"

        def _cookie_header(self, val: str, max_age: int) -> str:
            sec = "; Secure" if self._is_https_request() else ""
            return f"{_SESSION_COOKIE_NAME}={val}; HttpOnly; Path=/; SameSite=Lax; Max-Age={int(max_age)}{sec}"

        def _clear_cookie_header(self) -> str:
            return self._cookie_header("", 0)

        def _extract_session_cookie(self) -> str:
            raw_cookie = self.headers.get("Cookie") or ""
            if not raw_cookie:
                return ""
            jar = SimpleCookie()
            try:
                jar.load(raw_cookie)
            except Exception:
                return ""
            morsel = jar.get(_SESSION_COOKIE_NAME)
            return str(morsel.value) if (morsel and morsel.value) else ""

        def _revoke_current_cookie(self) -> None:
            sid = self._extract_session_cookie()
            if not sid:
                return
            if sid.startswith("p."):
                state.admin_auth.revoke_session_cookie(sid)
            else:
                with session_lock:
                    admin_sessions.pop(sid, None)

        def _remote_auth_state(self) -> tuple[str, dict[str, Any]]:
            if not require_remote_token or self._is_loopback_client():
                return "authenticated", {"method": "local", "username": ""}
            supplied_admin = (self.headers.get("X-WCTX-Admin-Token") or "").strip()
            if eff_admin_token and supplied_admin and hmac.compare_digest(supplied_admin, eff_admin_token):
                return "authenticated", {"method": "admin_token", "username": "admin"}
            auth_hdr = (self.headers.get("Authorization") or "").strip()
            if auth_hdr.lower().startswith("bearer "):
                if _verify_admin_token(auth_hdr[7:]) is not None:
                    return "authenticated", {"method": "admin_token", "username": "admin"}
            sid = self._extract_session_cookie()
            if sid:
                if sid.startswith("p."):
                    st_pw, claims = state.admin_auth.verify_session_cookie(sid)
                    if st_pw in {"must_change_password", "authenticated"} and claims is not None:
                        return st_pw, {
                            "method": "password",
                            "username": str(claims.get("u") or ""),
                            "jti": str(claims.get("jti") or ""),
                        }
                else:
                    now = time.monotonic()
                    with session_lock:
                        rec = admin_sessions.get(sid)
                        if rec and now >= rec[1]:
                            admin_sessions.pop(sid, None)
                            rec = None
                    if rec and _token_hash_still_active(rec[0]):
                        return "authenticated", {"method": "token", "username": "token"}
            return "none", {}

        def _is_remote_authenticated(self) -> bool:
            return self._remote_auth_state()[0] == "authenticated"

        def _deny_remote_api(self) -> bool:
            auth_st, _ = self._remote_auth_state()
            if auth_st == "authenticated":
                return False
            if auth_st == "must_change_password":
                self._send_json(
                    403,
                    {"error": "初次登录必须先修改默认密码", "code": "PASSWORD_CHANGE_REQUIRED"},
                )
                return True
            self._send_json(401, {"error": "Unauthorized: admin login required"})
            return True

        def _render_remote_gate_page(self) -> bool:
            auth_st, meta = self._remote_auth_state()
            if auth_st == "authenticated":
                return False
            if auth_st == "must_change_password":
                f_csrf = state.admin_auth.mint_form_csrf(meta["jti"])
                self._send_html(
                    200,
                    _render_force_password_change_html(
                        username=meta.get("username") or state.admin_auth.get_username(),
                        form_csrf=f_csrf,
                    ),
                )
                return True
            self._send_html(
                200,
                _render_remote_login_html(
                    show_default_hint=state.admin_auth.is_must_change_password(),
                    prefill_username=state.admin_auth.get_username(),
                ),
            )
            return True

        def _read_auth_payload(self) -> tuple[dict[str, str], bool, str | None]:
            ctype = (self.headers.get("Content-Type") or "").lower()
            is_json = "application/json" in ctype
            try:
                clen = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                clen = 0
            if clen < 0 or clen > 16384:
                return {}, is_json, "请求体大小无效"
            raw_bytes = self.rfile.read(clen) if clen > 0 else b""
            data: dict[str, str] = {}
            if is_json:
                try:
                    jobj = json.loads(raw_bytes.decode("utf-8", errors="replace") or "{}")
                    if isinstance(jobj, dict):
                        for k, v in jobj.items():
                            data[str(k)] = "" if v is None else str(v)
                except ValueError:
                    return {}, is_json, "JSON 请求格式无效"
            else:
                form_qs = parse_qs(raw_bytes.decode("utf-8", errors="replace"), keep_blank_values=True)
                for k, vals in form_qs.items():
                    data[str(k)] = vals[0] if vals else ""
            return data, is_json, None

        def _is_same_origin_allowed(self) -> bool:
            if not self._is_allowed_host():
                return False
            origin = (self.headers.get("Origin") or "").strip()
            if not origin:
                return True
            if self._cors_origin():
                return True
            req_host = (self.headers.get("Host") or "").strip().lower()
            if req_host and origin.lower() in {f"http://{req_host}", f"https://{req_host}"}:
                return True
            return False

        def _send_html(
            self, status: int, html_text: str, extra_headers: dict[str, str] | None = None
        ) -> None:
            raw = html_text.encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Frame-Options", "DENY")
                for hk, hv in self._cors_headers().items():
                    self.send_header(hk, hv)
                if extra_headers:
                    for hk, hv in extra_headers.items():
                        self.send_header(hk, hv)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True

        def _send_redirect(
            self,
            location: str,
            cookie_val: str | None = None,
            clear_cookie: bool = False,
            max_age: int = _SESSION_TTL_SECONDS,
        ) -> None:
            try:
                self.send_response(303)
                self.send_header("Location", location)
                self.send_header("Cache-Control", "no-store")
                if cookie_val is not None:
                    self.send_header("Set-Cookie", self._cookie_header(cookie_val, max_age))
                elif clear_cookie:
                    self.send_header("Set-Cookie", self._clear_cookie_header())
                self.send_header("Content-Length", "0")
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True

        def _send_bytes(
            self,
            status: int,
            data: bytes,
            content_type: str,
            cache_control: str = "public, max-age=3600",
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", cache_control)
                self.send_header("X-Frame-Options", "DENY")
                for hk, hv in self._cors_headers().items():
                    self.send_header(hk, hv)
                for hk, hv in (extra_headers or {}).items():
                    self.send_header(hk, hv)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True

        def _require_admin_csrf(self) -> bool:
            if not self._is_allowed_host():
                self.close_connection = True
                self._send_json(403, {"error": "Disallowed Host header (DNS rebinding guard)"}, {"Connection": "close"})
                return False
            supplied_admin = (self.headers.get("X-WCTX-Admin-Token") or "").strip()
            has_valid_admin = bool(
                eff_admin_token and supplied_admin and hmac.compare_digest(supplied_admin, eff_admin_token)
            )
            origin = (self.headers.get("Origin") or "").strip()
            if origin and not self._cors_origin(allow_null_for_sidecar=has_valid_admin):
                self.close_connection = True
                self._send_json(403, {"error": "Cross-origin admin request blocked"}, {"Connection": "close"})
                return False
            if has_valid_admin:
                return True
            supplied_csrf = (self.headers.get("X-WCTX-CSRF") or "").strip()
            if supplied_csrf and hmac.compare_digest(supplied_csrf, csrf_token):
                return True
            self.close_connection = True
            self._send_json(
                403,
                {"error": "Missing or invalid X-WCTX-CSRF / X-WCTX-Admin-Token session token"},
                {"Connection": "close"},
            )
            return False

        def do_OPTIONS(self) -> None:  # noqa: N802
            if not self._is_allowed_host():
                self._send_empty(403)
                return
            origin = (self.headers.get("Origin") or "").strip()
            req_hdrs = (self.headers.get("Access-Control-Request-Headers") or "").lower()
            is_admin_preflight = bool(eff_admin_token) and "x-wctx-admin-token" in req_hdrs
            if origin and not self._cors_origin(allow_null_for_sidecar=is_admin_preflight):
                self._send_empty(403)
                return
            self._send_empty(204, {"Access-Control-Max-Age": "600"})

        def _gateway_base_url(self) -> str:
            actual_port = self.server.server_address[1]  # type: ignore[attr-defined]
            disp_host = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
            return f"http://{disp_host}:{actual_port}"

        def _bootstrap_payload(self) -> dict[str, Any]:
            _, auth_meta = self._remote_auth_state()
            return {
                "csrfToken": csrf_token,
                "version": __version__,
                "mode": "desktop" if eff_admin_token else "web",
                "gatewayBaseUrl": self._gateway_base_url(),
                "instanceId": state.instance_id,
                "fp": state.fp,
                "uiDist": (ui_dist_dir / "index.html").is_file(),
                "remoteAuthMode": bool(require_remote_token and not self._is_loopback_client()),
                "authUsername": str(auth_meta.get("username") or state.admin_auth.get_username()),
                "authMethod": str(auth_meta.get("method") or "local"),
            }

        def _serve_ui_index(self) -> None:
            boot = self._bootstrap_payload()
            dist_index = ui_dist_dir / "index.html"
            if dist_index.is_file():
                html = dist_index.read_text(encoding="utf-8")
                boot_script = f'<script>window.__WCTX_BOOTSTRAP__={json.dumps(boot, ensure_ascii=False)};</script>'
                if "</head>" in html:
                    html = html.replace("</head>", f"{boot_script}</head>", 1)
                else:
                    html = boot_script + html
                self._send_html(200, html)
                return
            self._send_html(200, render_console_html(boot))

        def _try_serve_static(self, path: str) -> bool:
            if not ui_dist_dir.is_dir():
                return False
            rel = path.lstrip("/")
            if not rel or ".." in rel.split("/"):
                return False
            cand = (ui_dist_dir / rel).resolve()
            if ui_dist_dir.resolve() not in cand.parents or not cand.is_file():
                return False
            ctype, _ = mimetypes.guess_type(str(cand))
            if not ctype:
                ctype = "application/octet-stream"
            elif ctype.startswith("text/") or ctype in {"application/javascript", "application/json", "image/svg+xml"}:
                ctype = f"{ctype}; charset=utf-8"
            self._send_bytes(200, cand.read_bytes(), ctype)
            return True

        def _handle_logs_sse(self, qs: dict[str, list[str]]) -> None:
            if not self._require_admin_csrf():
                return
            after_raw = (self.headers.get("Last-Event-ID") or (qs.get("after_id") or ["0"])[0] or "0").strip()
            try:
                cursor_id = max(0, int(after_raw))
            except ValueError:
                cursor_id = 0

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            for hk, hv in self._cors_headers().items():
                self.send_header(hk, hv)
            self.end_headers()

            try:
                self.wfile.write(b"retry: 1500\n\n")
                if cursor_id == 0:
                    init_items = state.telemetry.list_invocations(limit=40)["items"]
                    init_items.reverse()
                    if init_items:
                        cursor_id = max(int(x["id"]) for x in init_items)
                        payload = json.dumps({"items": init_items, "latest_id": cursor_id}, ensure_ascii=False)
                        self.wfile.write(f"id: {cursor_id}\nevent: init\ndata: {payload}\n\n".encode("utf-8"))
                else:
                    cursor_id = max(cursor_id, 0)
                self.wfile.flush()

                last_ping = time.monotonic()
                while not stop_evt.is_set():
                    new_rows = state.telemetry.tail_after(cursor_id, limit=50)
                    if new_rows:
                        for row in new_rows:
                            cursor_id = max(cursor_id, int(row["id"]))
                            data_line = json.dumps(row, ensure_ascii=False)
                            self.wfile.write(f"id: {cursor_id}\nevent: log\ndata: {data_line}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        last_ping = time.monotonic()
                    elif (time.monotonic() - last_ping) >= 1.0:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        last_ping = time.monotonic()
                    stop_evt.wait(0.25)
            except (OSError, BrokenPipeError, ConnectionResetError):
                return

        def _handle_assistant_ask(
            self,
            *,
            body: dict[str, Any],
            vault_id: str,
            question: str,
            llm_runtime: dict[str, Any],
            vault_cfg: VaultConfig,
            principal_spec: dict[str, Any] | None,
        ) -> None:
            target_principal, _ = state._resolve_playground_principal(principal_spec)
            cancel_token = state._assistant_sessions.begin()
            started = time.monotonic()
            channel = "none"
            route_s = ""
            wiki_cnt = 0
            prim_cnt = 0
            mem_cnt = 0
            acl_flt = 0
            missing_c: list[str] = []
            hit_srcs: list[str] = []
            is_err = False
            err_txt = ""
            client_disconnected = False

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            for hk, hv in self._cors_headers().items():
                self.send_header(hk, hv)
            self.end_headers()
            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            self.close_connection = True

            def _write_sse(ev_name: str, payload: Any) -> None:
                data_s = json.dumps(payload, ensure_ascii=False)
                raw = f"event: {ev_name}\ndata: {data_s}\n\n".encode("utf-8")
                self.wfile.write(raw)
                self.wfile.flush()

            def _is_client_closed() -> bool:
                try:
                    r, _, _ = select.select([self.connection], [], [], 0.0)
                    if r:
                        peek = self.connection.recv(1, socket.MSG_PEEK)
                        if peek == b"":
                            return True
                except OSError:
                    return True
                return False

            try:
                for ev_name, payload in assistant_answer(
                    retrieve_fn=lambda q, ext: state.inspect_playground(
                        vault_id=vault_id,
                        question=q,
                        mode="wiki_context",
                        principal_spec=principal_spec,
                        expanded_terms=ext,
                        record_telemetry=False,
                    ),
                    question=question,
                    history=body.get("history") if isinstance(body.get("history"), list) else None,
                    llm_runtime=llm_runtime,
                    cancel_token=cancel_token,
                    check_cancelled=_is_client_closed,
                    stream_read_timeout=state._assistant_stream_timeout,
                    plain_read_timeout=state._assistant_plain_timeout,
                    total_timeout_sec=state._assistant_total_timeout,
                ):
                    if ev_name == "evidence":
                        res_obj = payload.get("result") if isinstance(payload, dict) else {}
                        if isinstance(res_obj, dict):
                            route_s = str(res_obj.get("route") or "")
                            wiki_cnt = int(res_obj.get("wiki_count") or 0)
                            prim_cnt = int(res_obj.get("primary_count") or 0)
                            mem_cnt = int(res_obj.get("memory_count") or 0)
                            acl_flt = int(res_obj.get("acl_filtered_count") or 0)
                            missing_c = list(res_obj.get("missing_concepts") or [])
                            hit_srcs = [
                                str(h.get("source"))
                                for h in (*(res_obj.get("wiki_hits") or []), *(res_obj.get("primary_hits") or []))
                                if isinstance(h, dict) and h.get("source")
                            ]
                        _write_sse("evidence", payload)
                    elif ev_name == "thinking":
                        _write_sse("thinking", {"thinking": bool(payload)})
                    elif ev_name == "delta":
                        _write_sse("delta", {"text": str(payload)})
                    elif ev_name == "ping":
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                    elif ev_name == "done":
                        if isinstance(payload, dict):
                            channel = str(payload.get("channel") or "stream")
                        _write_sse("done", payload)
                    elif ev_name == "error":
                        is_err = True
                        err_txt = str(payload or "生成失败")
                        _write_sse("error", {"error": err_txt})
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                client_disconnected = True
                is_err = True
                err_txt = "客户端断开连接"
                cancel_token.cancel()
            except Exception as exc:
                is_err = True
                err_txt = str(exc) or "问答内部异常"
                cancel_token.cancel()
                if not client_disconnected:
                    try:
                        _write_sse("error", {"error": err_txt})
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        pass
            finally:
                cancel_token.cancel()
                state._assistant_sessions.finish(cancel_token)
                self.close_connection = True
                omit_q = is_private_vault(vault_cfg, vault_id=vault_id, config_dir=state.config_dir)
                state.telemetry.record({
                    "client": "assistant",
                    "mode": channel,
                    "principal_uid": target_principal.uid,
                    "vault_id": vault_id,
                    "tool": "assistant_ask",
                    "query": "" if omit_q else question,
                    "omit_query": omit_q,
                    "route": route_s,
                    "elapsed_ms": round((time.monotonic() - started) * 1000.0, 2),
                    "wiki_count": wiki_cnt,
                    "primary_count": prim_cnt,
                    "memory_count": mem_cnt,
                    "acl_filtered_count": acl_flt,
                    "missing_concepts": missing_c,
                    "hit_sources": hit_srcs,
                    "is_error": is_err,
                    "error_text": err_txt[:300],
                })

        def _prepare_assistant_pool_context(
            self,
            body: dict[str, Any],
            *,
            register_conv_turn: bool,
        ) -> dict[str, Any] | None:
            q_str = str(body.get("question") or "").strip()
            if not q_str:
                self._send_json(400, {"error": "请提供问题"})
                return None
            use_dingtalk_live = bool(body.get("use_dingtalk_live", False))
            dingtalk_profile_label = ""
            if use_dingtalk_live:
                try:
                    dt_prof, dt_cfg = state._require_dingtalk_profile()
                    dingtalk_profile_label = str(dt_cfg.get("corp_name") or dt_prof)
                except DwsError as exc:
                    self._send_json(401, {"error": str(exc)})
                    return None
            raw_vids = body.get("vault_ids")
            if raw_vids is None and use_dingtalk_live:
                raw_vids = []
            if not isinstance(raw_vids, list) or (not raw_vids and not use_dingtalk_live):
                self._send_json(400, {"error": "请至少选择一个知识库"})
                return None
            req_vids: list[str] = []
            for rv in raw_vids:
                vs = str(rv or "").strip()
                if vs and vs not in req_vids:
                    req_vids.append(vs)
            if not req_vids and not use_dingtalk_live:
                self._send_json(400, {"error": "请至少选择一个知识库"})
                return None

            req_conv_id = ""
            existing_conv: dict[str, Any] | None = None
            if register_conv_turn:
                req_conv_id = str(body.get("conv_id") or "").strip()
                if req_conv_id:
                    try:
                        req_conv_id = state.conversations.validate_conv_id(req_conv_id)
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                        return None
                    if state.conversations.is_tombstoned(req_conv_id):
                        self._send_json(404, {"error": "该对话已被删除，请新建对话"})
                        return None
                    existing_conv = state.conversations.get_conversation(req_conv_id)

            rt = state._resolve_assistant_llm_runtime()
            cur_base = str(rt.get("base_url") or "").strip().rstrip("/")
            cur_model = str(rt.get("model") or "").strip()
            cur_local = is_local_llm_url(cur_base) if cur_base else False
            if not rt.get("ready") or not cur_base or not cur_model:
                self._send_json(400, {"error": "尚未配置可用的大模型"})
                return None

            with state._lock:
                cdata = state._load_console_data()
                rem_doc = state._load_remotes_doc()
            asst = cdata.get("assistant") if isinstance(cdata.get("assistant"), dict) else {}
            enabled_vaults = asst.get("enabled_vaults") if isinstance(asst.get("enabled_vaults"), dict) else {}
            conf_map = (
                asst.get("remote_undeclared_confirmations")
                if isinstance(asst.get("remote_undeclared_confirmations"), dict)
                else {}
            )
            creds = rem_doc.get("credentials") if isinstance(rem_doc.get("credentials"), dict) else {}
            vault_rows = {
                str(v.get("id")): dict(v)
                for v in (cdata.get("vaults") or [])
                if isinstance(v, dict) and str(v.get("id") or "").strip()
            }

            # Build full @alias -> [vid, ...] map across local VaultConfig.name and remote name
            alias_to_vids: dict[str, list[str]] = {}
            loaded_local_cfgs: dict[str, tuple[Path, VaultConfig]] = {}

            def _reg_alias(alias: str, target_vid: str) -> None:
                key = str(alias or "").strip()
                if not key:
                    return
                bucket = alias_to_vids.setdefault(key, [])
                if target_vid not in bucket:
                    bucket.append(target_vid)

            for vid, vrec in vault_rows.items():
                _reg_alias(vid, vid)
                if vrec.get("kind") != "remote":
                    raw_p = str(vrec.get("path") or "").strip()
                    if not raw_p:
                        continue
                    try:
                        vpath = Path(raw_p).expanduser().resolve()
                        vcfg = VaultConfig.load(vpath)
                    except (OSError, ValueError):
                        continue
                    loaded_local_cfgs[vid] = (vpath, vcfg)
                    _reg_alias(str(getattr(vcfg, "name", "") or ""), vid)
                else:
                    _reg_alias(str(vrec.get("name") or ""), vid)

            # Parse CJK-safe @vault_name / @vault_id mentions before remote preflight to crop unselected remotes
            locked_vids: list[str] = []
            ambiguous_mentions: dict[str, list[str]] = {}
            sorted_aliases = sorted(alias_to_vids.keys(), key=lambda s: (-len(s), s))
            if sorted_aliases:
                mention_pat = re.compile(
                    r"(?<![A-Za-z0-9_.+-])@("
                    + "|".join(re.escape(a) for a in sorted_aliases)
                    + r")(?![A-Za-z0-9_-])"
                )
                for m in mention_pat.finditer(q_str):
                    alias = m.group(1)
                    cands = alias_to_vids.get(alias) or []
                    if not cands:
                        continue
                    enabled_cands = [
                        v for v in cands if isinstance(enabled_vaults.get(v), dict)
                    ]
                    if not enabled_cands:
                        self._send_json(403, {"error": f"指定的知识库 '@{alias}' 尚未开启内置问答，请先授权开启"})
                        return None
                    in_req = [v for v in enabled_cands if v in req_vids]
                    chosen = in_req if in_req else enabled_cands
                    if len(chosen) > 1:
                        ambiguous_mentions[alias] = list(chosen)
                        cand_metas: list[dict[str, Any]] = []
                        for cvid in chosen:
                            crec = vault_rows[cvid]
                            if crec.get("kind") != "remote":
                                lvcfg = loaded_local_cfgs.get(cvid, (None, None))[1]
                                l_sens = is_private_vault(lvcfg, vault_id=cvid, config_dir=state.config_dir) if lvcfg is not None else False
                                l_eg = (
                                    resolve_vault_llm_egress(getattr(lvcfg, "llm_egress", ""), vault_sensitive=l_sens)
                                    if lvcfg is not None
                                    else "allow"
                                )
                                cand_metas.append({
                                    "id": cvid,
                                    "kind": "local",
                                    "sensitive": l_sens,
                                    "vault_llm_egress": l_eg,
                                    "llm_egress": l_eg,
                                })
                            else:
                                csens = bool(crec.get("cached_sensitive") is True)
                                cv_eg = str(crec.get("cached_vault_llm_egress") or crec.get("cached_llm_egress") or "")
                                cegress = resolve_effective_llm_egress(
                                    str(crec.get("cached_llm_egress") or ""),
                                    vault_sensitive=csens,
                                    vault_llm_egress=cv_eg,
                                )
                                cand_metas.append({
                                    "id": cvid,
                                    "kind": "remote",
                                    "sensitive": csens,
                                    "vault_llm_egress": cv_eg or ("only_local" if csens else "undeclared"),
                                    "llm_egress": cegress,
                                })
                        cand_pool = validate_sensitive_pool_selection(cand_metas)
                        if not cand_pool.get("allowed"):
                            hints = "、".join(f"@{cv}" for cv in chosen)
                            self._send_json(
                                403,
                                {"error": f"同名知识库 '@{alias}' 触发敏感库隔离冲突，请改用唯一 ID 精确指定（{hints}）：{cand_pool['error']}"},
                            )
                            return None
                    for cvid in chosen:
                        if cvid not in locked_vids:
                            locked_vids.append(cvid)
            if locked_vids:
                req_vids = locked_vids

            local_specs: list[tuple[str, dict[str, Any], Path, VaultConfig]] = []
            remote_specs: list[tuple[str, dict[str, Any], str, str, str]] = []

            for vid in req_vids:
                vrec = vault_rows.get(vid)
                if vrec is None:
                    self._send_json(404, {"error": f"未找到知识库 '{vid}'"})
                    return None
                auth_rec = enabled_vaults.get(vid)
                if not isinstance(auth_rec, dict):
                    self._send_json(403, {"error": f"知识库 '{vid}' 尚未开启内置问答，请先授权开启"})
                    return None

                if vrec.get("kind") != "remote":
                    if vid in loaded_local_cfgs:
                        vpath, vcfg = loaded_local_cfgs[vid]
                    else:
                        vpath = state.get_vault_path(vid)
                        vcfg = VaultConfig.load(vpath)
                    try:
                        assert_vault_llm_allowed(vcfg, cur_base, vault_id=vid, config_dir=state.config_dir)
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                        return None
                    local_specs.append((vid, vrec, vpath, vcfg))
                else:
                    if bool(vrec.get("disconnected")):
                        self._send_json(403, {"error": f"远程知识库 '{vid}' 已断开连接，请先一键重连"})
                        return None
                    if bool(vrec.get("access_revoked")):
                        self._send_json(403, {"error": f"远程知识库 '{vid}' 权限已被服务端收回，无法用于问答"})
                        return None
                    gw = str(vrec.get("gateway_url") or "").strip().rstrip("/")
                    rvid = str(vrec.get("remote_vault_id") or vid).strip()
                    tok = str((creds.get(vid) or {}).get("token") or "").strip()
                    remote_specs.append((vid, vrec, gw, rvid, tok))

            # Reject local-private / DingTalk live + any remote mixing up front without touching remote gateways
            if (
                use_dingtalk_live
                or any(is_private_vault(vcfg, vault_id=lv, config_dir=state.config_dir) for lv, _, _, vcfg in local_specs)
            ) and remote_specs:
                self._send_json(403, {"error": "敏感库或钉钉实时查询严禁与任何远端知识库混合提问"})
                return None

            cancel_token = state._assistant_sessions.begin()
            slot_active = True
            registered_conv = ""
            if register_conv_turn and req_conv_id:
                state.conversations.register_active(req_conv_id, cancel_token)
                registered_conv = req_conv_id

            def _cleanup_early() -> None:
                nonlocal slot_active
                if registered_conv:
                    state.conversations.unregister_active(registered_conv, cancel_token)
                if slot_active:
                    state._assistant_sessions.finish(cancel_token)
                    slot_active = False

            def _send_sse_headers() -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-transform")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Connection", "close")
                for hk, hv in self._cors_headers().items():
                    self.send_header(hk, hv)
                self.end_headers()
                try:
                    self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                self.close_connection = True

            def _write_sse(ev_name: str, payload: Any) -> None:
                data_s = json.dumps(payload, ensure_ascii=False)
                self.wfile.write(f"event: {ev_name}\ndata: {data_s}\n\n".encode("utf-8"))
                self.wfile.flush()

            def _is_client_closed() -> bool:
                try:
                    r, _, _ = select.select([self.connection], [], [], 0.0)
                    if r:
                        peek = self.connection.recv(1, socket.MSG_PEEK)
                        if peek == b"":
                            return True
                except OSError:
                    return True
                return False

            # Step 2: Deduplicated concurrent cancellable /v1/vaults preflight (4s timeout)
            remote_live_results: dict[tuple[str, str], tuple[dict[str, dict[str, Any]] | None, str, int]] = {}
            if remote_specs:
                unique_pairs = list({(gw, tok) for _, _, gw, _, tok in remote_specs if gw and tok})
                if unique_pairs:
                    def _preflight_pair(pair: tuple[str, str]) -> tuple[tuple[str, str], dict[str, dict[str, Any]] | None, str, int]:
                        gw_u, tok_u = pair
                        try:
                            return pair, _fetch_remote_vaults_cancellable(gw_u, tok_u, cancel_token=cancel_token, timeout=4.0), "", 200
                        except AssistantCancelled as exc:
                            return pair, None, str(exc), 499
                        except RemoteGatewayError as exc:
                            return pair, None, str(exc), exc.status_code or 502
                        except Exception as exc:
                            return pair, None, str(exc), 502

                    with ThreadPoolExecutor(max_workers=min(4, len(unique_pairs))) as pool:
                        for pair, vmap, err_s, code in pool.map(_preflight_pair, unique_pairs):
                            remote_live_results[pair] = (vmap, err_s, code)

            if cancel_token.is_cancelled or _is_client_closed():
                if not cancel_token.is_cancelled:
                    cancel_token.cancel(reason="user")
                try:
                    cancel_payload = _cancel_error_payload(cancel_token.cancel_reason, state._assistant_total_timeout)
                    if register_conv_turn:
                        _send_sse_headers()
                        _write_sse("error", cancel_payload)
                    else:
                        self._send_json(499, cancel_payload)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                finally:
                    _cleanup_early()
                return None

            # Validate remote policies & exclude offline remotes cleanly
            effective_metas: list[dict[str, Any]] = []
            local_services: dict[str, Any] = {}
            remote_bindings: dict[str, dict[str, Any]] = {}
            excluded_vaults: list[dict[str, str]] = []
            vault_catalog: list[dict[str, Any]] = []
            stale_confirm_vids: list[str] = []

            for vid, _vrec, vpath, vcfg in local_specs:
                svc = state.gateway.services.get(vid) or state.gateway.upsert_vault(vid, vpath)
                try:
                    st = svc.tool_status()
                except IndexUnavailableError:
                    excluded_vaults.append({
                        "id": vid,
                        "name": vcfg.name or vid,
                        "error": "知识库索引尚未生成（可能仍在同步中）",
                    })
                    continue
                local_services[vid] = svc
                l_priv = is_private_vault(vcfg, vault_id=vid, config_dir=state.config_dir)
                l_eg = resolve_vault_llm_egress(vcfg.llm_egress, vault_sensitive=l_priv)
                meta = {
                    "id": vid,
                    "name": vcfg.name or vid,
                    "kind": "local",
                    "sensitive": l_priv,
                    "vault_llm_egress": l_eg,
                    "llm_egress": l_eg,
                    "supports_search": True,
                }
                effective_metas.append(meta)
                vault_catalog.append({
                    "id": vid,
                    "name": vcfg.name or vid,
                    "docs": int(st.get("docs") or 0),
                    "domain_profile": dict(getattr(vcfg, "domain_profile", None) or {}),
                    "manual_description": "",
                    "supports_search": True,
                })

            for vid, vrec, gw, rvid, tok in remote_specs:
                v_label = str(vrec.get("name") or rvid)
                if not gw or not tok:
                    excluded_vaults.append({"id": vid, "name": v_label, "error": "缺少远端网关地址或访问令牌"})
                    continue
                vmap, err_s, st_code = remote_live_results.get((gw, tok), (None, "远端预检失败", 502))
                if vmap is None:
                    excluded_vaults.append({"id": vid, "name": v_label, "error": err_s or f"远端异常 ({st_code})"})
                    continue
                matched = vmap.get(rvid)
                if matched is None:
                    excluded_vaults.append({"id": vid, "name": v_label, "error": f"远端网关未授权或不存在知识库 '{rvid}'"})
                    continue

                is_sens = bool(matched.get("sensitive") is True)
                rem_v_eg = str(matched.get("vault_llm_egress") or matched.get("llm_egress") or "")
                eff_egress = resolve_effective_llm_egress(
                    str(matched.get("llm_egress") or ""),
                    vault_sensitive=is_sens,
                    vault_llm_egress=rem_v_eg,
                )
                if eff_egress != "undeclared" and vid in conf_map:
                    stale_confirm_vids.append(vid)

                if eff_egress == "forbid":
                    if stale_confirm_vids:
                        def _prune_1(tx: _StateTx) -> None:
                            cm = (tx.console.get("assistant") or {}).get("remote_undeclared_confirmations")
                            if isinstance(cm, dict):
                                for sv in stale_confirm_vids:
                                    cm.pop(sv, None)
                        state._mutate_state(_prune_1)
                    _cleanup_early()
                    self._send_json(403, {"error": f"远端库 '{v_label}' 已被提供方声明为禁止大模型访问 (forbid)"})
                    return None

                if (is_sens or eff_egress == "only_local") and not cur_local:
                    if stale_confirm_vids:
                        def _prune_2(tx: _StateTx) -> None:
                            cm = (tx.console.get("assistant") or {}).get("remote_undeclared_confirmations")
                            if isinstance(cm, dict):
                                for sv in stale_confirm_vids:
                                    cm.pop(sv, None)
                        state._mutate_state(_prune_2)
                    _cleanup_early()
                    self._send_json(403, {"error": f"远端库 '{v_label}' 仅允许本机回环地址模型，禁止使用外部大模型"})
                    return None

                if eff_egress == "undeclared" and not _is_undeclared_confirmed(
                    conf_map,
                    vid,
                    gateway_url=gw,
                    remote_vault_id=rvid,
                    base_url=cur_base,
                    model=cur_model,
                ):
                    _cleanup_early()
                    self._send_json(403, {"error": f"远端库 '{v_label}' 未声明云端大模型访问策略 (undeclared)，请先完成安全确认"})
                    return None

                rem_supports_search = bool(matched.get("supports_search") is True)
                rem_supports_visual = bool(matched.get("supports_visual") is True)
                rem_undec_conf = eff_egress != "undeclared" or _is_undeclared_confirmed(
                    conf_map,
                    vid,
                    gateway_url=gw,
                    remote_vault_id=rvid,
                    base_url=cur_base,
                    model=cur_model,
                )
                eff_vis_target_ask = _resolve_effective_visual_target_url(rt)
                rem_visual_allowed = bool(
                    rem_supports_visual
                    and eff_egress != "forbid"
                    and rem_undec_conf
                    and (
                        (not is_sens and eff_egress not in RESTRICTED_EGRESS)
                        or (bool(eff_vis_target_ask) and is_local_llm_url(eff_vis_target_ask))
                    )
                )
                meta = {
                    "id": vid,
                    "name": str(matched.get("name") or v_label),
                    "kind": "remote",
                    "sensitive": is_sens,
                    "vault_llm_egress": rem_v_eg or ("only_local" if is_sens else "undeclared"),
                    "llm_egress": eff_egress,
                    "undeclared_confirmed": rem_undec_conf,
                    "supports_search": rem_supports_search,
                    "supports_visual": rem_supports_visual,
                    "remote_visual_allowed": rem_visual_allowed,
                }
                effective_metas.append(meta)
                remote_bindings[vid] = {
                    "gateway_url": gw,
                    "remote_vault_id": rvid,
                    "token": tok,
                    "sensitive": is_sens,
                    "vault_llm_egress": rem_v_eg or ("only_local" if is_sens else "undeclared"),
                    "llm_egress": eff_egress,
                    "undeclared_confirmed": rem_undec_conf,
                    "supports_search": rem_supports_search,
                    "supports_visual": rem_supports_visual,
                    "remote_visual_allowed": rem_visual_allowed,
                }
                vault_catalog.append({
                    "id": vid,
                    "name": str(matched.get("name") or v_label),
                    "docs": int(matched.get("docs") or 0),
                    "domain_profile": dict(matched.get("domain_profile") or {}),
                    "manual_description": str(vrec.get("manual_description") or ""),
                    "supports_search": rem_supports_search,
                    "supports_visual": rem_supports_visual,
                    "remote_visual_allowed": rem_visual_allowed,
                })

            if stale_confirm_vids:
                def _prune_stale_ask(tx: _StateTx) -> None:
                    cm = (tx.console.get("assistant") or {}).get("remote_undeclared_confirmations")
                    if isinstance(cm, dict):
                        for sv in stale_confirm_vids:
                            cm.pop(sv, None)
                    else:
                        tx.save_console = False

                state._mutate_state(_prune_stale_ask)

            if use_dingtalk_live:
                effective_metas.append(
                    {
                        "id": "__dingtalk_live__",
                        "name": f"钉钉实时（{dingtalk_profile_label}）",
                        "kind": "local",
                        "sensitive": True,
                        "llm_egress": "only_local",
                        "supports_search": False,
                    }
                )
            if not effective_metas:
                _cleanup_early()
                err_detail = "; ".join(f"{e['name']}: {e['error']}" for e in excluded_vaults) or "没有可用的知识库"
                self._send_json(502, {"error": f"所选远端知识库均不可达：{err_detail}"})
                return None

            pool_check = validate_sensitive_pool_selection(effective_metas)
            if not pool_check.get("allowed"):
                _cleanup_early()
                err_msg = str(pool_check["error"])
                if ambiguous_mentions:
                    hint_parts = [
                        f"'@{al}' ({'、'.join('@' + cv for cv in cvs)})"
                        for al, cvs in ambiguous_mentions.items()
                    ]
                    err_msg = f"{err_msg}（同名库请使用唯一 ID 精确指定：{'；'.join(hint_parts)}）"
                self._send_json(403, {"error": err_msg})
                return None

            session_is_sensitive = bool(pool_check["session_is_sensitive"])
            force_omit_query = bool(pool_check["force_omit_query"])
            effective_vids = [m["id"] for m in effective_metas]

            eff_conv_id = ""
            turn_id = ""
            hist_payload = body.get("history") if isinstance(body.get("history"), list) else None
            if register_conv_turn:
                if existing_conv is not None and session_is_sensitive:
                    _cleanup_early()
                    self._send_json(403, {"error": "已落盘的普通对话不可混入敏感或仅本机库，请开启无痕会话"})
                    return None

                if not session_is_sensitive:
                    eff_conv_id = req_conv_id or state.conversations.new_conv_id()
                    if eff_conv_id != registered_conv:
                        state.conversations.register_active(eff_conv_id, cancel_token)
                        registered_conv = eff_conv_id
                    try:
                        turn_id = state.conversations.begin_turn(
                            conv_id=eff_conv_id,
                            question=q_str,
                            model_signature={"base_url": cur_base, "model": cur_model},
                            vault_ids=effective_vids,
                        )
                    except KeyError:
                        _cleanup_early()
                        self._send_json(404, {"error": "该对话已被删除，请新建对话"})
                        return None

                # Build compact history for multi-turn agent continuity (including interrupted/failed turns so "继续" keeps context)
                if hist_payload is None and existing_conv is not None:
                    hist_payload = []
                    for t in existing_conv.get("turns") or []:
                        if not isinstance(t, dict):
                            continue
                        t_q = str(t.get("question") or "").strip()
                        t_a = str(t.get("answer") or "")
                        t_st = str(t.get("status") or "").strip().lower()
                        t_err = str(t.get("error") or "").strip()
                        if not t_q:
                            continue
                        if (t_st == "done" and t_a.strip()) or t_st in {"error", "timeout", "cancelled"} or t_err:
                            hist_payload.append(
                                {
                                    "q": t_q,
                                    "a": t_a,
                                    "status": t_st or "done",
                                    "error": t_err[:200],
                                    "citations": t.get("citations") or [],
                                }
                            )

            return {
                "q_str": q_str,
                "rt": rt,
                "cur_base": cur_base,
                "cur_model": cur_model,
                "cancel_token": cancel_token,
                "cleanup_early": _cleanup_early,
                "send_sse_headers": _send_sse_headers,
                "write_sse": _write_sse,
                "is_client_closed": _is_client_closed,
                "effective_metas": effective_metas,
                "effective_vids": effective_vids,
                "local_services": local_services,
                "remote_bindings": remote_bindings,
                "excluded_vaults": excluded_vaults,
                "vault_catalog": vault_catalog,
                "session_is_sensitive": session_is_sensitive,
                "force_omit_query": force_omit_query,
                "eff_conv_id": eff_conv_id,
                "turn_id": turn_id,
                "hist_payload": hist_payload,
                "use_dingtalk_live": use_dingtalk_live,
                "dingtalk_profile_label": dingtalk_profile_label,
            }

        def _handle_assistant_agent_ask(self, *, body: dict[str, Any]) -> None:
            ctx = self._prepare_assistant_pool_context(body, register_conv_turn=True)
            if ctx is None:
                return
            q_str = ctx["q_str"]
            rt = ctx["rt"]
            cancel_token = ctx["cancel_token"]
            _cleanup_early = ctx["cleanup_early"]
            _send_sse_headers = ctx["send_sse_headers"]
            _write_sse = ctx["write_sse"]
            _is_client_closed = ctx["is_client_closed"]
            effective_metas = ctx["effective_metas"]
            effective_vids = ctx["effective_vids"]
            local_services = ctx["local_services"]
            remote_bindings = ctx["remote_bindings"]
            excluded_vaults = ctx["excluded_vaults"]
            vault_catalog = ctx["vault_catalog"]
            session_is_sensitive = ctx["session_is_sensitive"]
            force_omit_query = ctx["force_omit_query"]
            eff_conv_id = ctx["eff_conv_id"]
            turn_id = ctx["turn_id"]
            hist_payload = ctx["hist_payload"]
            use_dingtalk_live = bool(ctx.get("use_dingtalk_live", False))
            dingtalk_profile_label = str(ctx.get("dingtalk_profile_label") or "")

            workbench_active = bool(body.get("workbench_active", False))
            req_ephemeral_ws_id = str(body.get("ephemeral_ws_id") or "").strip()
            explicit_visual_focus = bool(body.get("explicit_visual_focus", False))

            if session_is_sensitive:
                safe_eph = ""
                if req_ephemeral_ws_id:
                    try:
                        safe_eph = _validate_ws_id(req_ephemeral_ws_id)
                    except ValueError:
                        safe_eph = ""
                ws_id = state.workspaces.create_ephemeral_workspace(safe_eph or None)
                ws_is_ephemeral = True
            else:
                ws_info = state.workspaces.open_workspace(eff_conv_id)
                ws_id = str(ws_info["ws_id"])
                ws_is_ephemeral = False

            pool = state.workspaces.load_evidence_pool(ws_id, pool_cls=EvidencePool)
            tool_trace: list[dict[str, Any]] = []

            eff_vlm_base_url = _resolve_effective_visual_target_url(rt)
            rt_supports_vision = bool(rt.get("supports_vision", False))
            rt_vlm_ready = bool(rt.get("vlm_ready", False))
            vlm_cfg_for_exec: dict[str, Any] = {
                "base_url": str(rt.get("base_url") or "").strip().rstrip("/"),
                "vlm_base_url": eff_vlm_base_url,
                "vlm_model": str(rt.get("vlm_model") or "").strip(),
                "vlm_protocol": str(rt.get("vlm_protocol") or "openai").strip().lower(),
                "vlm_api_key": str(rt.get("vlm_api_key") or "").strip(),
            }
            vlm_prov_for_exec = None
            if (
                not rt_supports_vision
                and rt_vlm_ready
                and str(rt.get("vlm_mode") or "") == "env"
                and eff_vlm_base_url
                and (not session_is_sensitive or _net_is_local_llm_url(eff_vlm_base_url))
            ):
                vlm_prov_for_exec = HttpVLMProvider(
                    model=vlm_cfg_for_exec["vlm_model"],
                    api_key=vlm_cfg_for_exec["vlm_api_key"],
                    base_url=eff_vlm_base_url,
                    protocol=vlm_cfg_for_exec["vlm_protocol"],
                    require_loopback=bool(session_is_sensitive),
                )

            turn_visual_ready = bool((rt_supports_vision and rt.get("ready")) or rt_vlm_ready)
            if session_is_sensitive and (not eff_vlm_base_url or not is_local_llm_url(eff_vlm_base_url)):
                turn_visual_ready = False

            def _local_ctx(vid: str, query: str, focus_terms: list[str] | None, max_tokens: int) -> dict[str, Any]:
                svc = local_services[vid]
                args: dict[str, Any] = {"question": query, "max_tokens": int(max_tokens)}
                if focus_terms:
                    args["focus_terms"] = list(focus_terms)
                if force_omit_query or is_private_vault(svc.cfg, vault_id=vid, config_dir=state.config_dir):
                    args["omit_query"] = True
                return svc.tool_context(args, principal=Principal(uid="console-admin", groups=("admin",)))

            def _remote_ctx(
                vid: str,
                query: str,
                focus_terms: list[str] | None,
                max_tokens: int,
                omit_q: bool,
                ctok: CancelToken,
            ) -> dict[str, Any]:
                rb = remote_bindings[vid]
                payload: dict[str, Any] = {
                    "vault": rb["remote_vault_id"],
                    "question": query,
                    "max_tokens": int(max_tokens),
                }
                if focus_terms:
                    payload["focus_terms"] = list(focus_terms)
                if omit_q:
                    payload["omit_query"] = True
                return _http_json_request_cancellable(
                    f"{rb['gateway_url']}/v1/context",
                    method="POST",
                    token=rb["token"],
                    payload=payload,
                    connect_timeout=3.0,
                    read_timeout=12.0,
                    cancel_token=ctok,
                )

            def _local_read(
                vid: str,
                source: str,
                start_line: int | None,
                end_line: int | None,
                page_num: int | None,
                mode: str,
            ) -> dict[str, Any]:
                svc = local_services[vid]
                args: dict[str, Any] = {"source": source, "mode": mode}
                if mode == "lines":
                    if page_num is not None:
                        args["page_num"] = int(page_num)
                    else:
                        if start_line is not None:
                            args["start"] = int(start_line)
                        if end_line is not None:
                            args["end"] = int(end_line)
                if force_omit_query or is_private_vault(svc.cfg, vault_id=vid, config_dir=state.config_dir):
                    args["omit_query"] = True
                return svc.tool_read(args, principal=Principal(uid="console-admin", groups=("admin",)))

            def _remote_read(
                vid: str,
                source: str,
                start_line: int | None,
                end_line: int | None,
                page_num: int | None,
                mode: str,
                omit_q: bool,
                ctok: CancelToken,
            ) -> dict[str, Any]:
                rb = remote_bindings[vid]
                payload: dict[str, Any] = {
                    "vault": rb["remote_vault_id"],
                    "source": source,
                    "mode": mode,
                }
                if mode == "lines":
                    if page_num is not None:
                        payload["page_num"] = int(page_num)
                    else:
                        if start_line is not None:
                            payload["start"] = int(start_line)
                        if end_line is not None:
                            payload["end"] = int(end_line)
                if omit_q:
                    payload["omit_query"] = True
                return _http_json_request_cancellable(
                    f"{rb['gateway_url']}/v1/read",
                    method="POST",
                    token=rb["token"],
                    payload=payload,
                    connect_timeout=3.0,
                    read_timeout=12.0,
                    cancel_token=ctok,
                )

            def _on_tool_tel(info: dict[str, Any]) -> None:
                omit_row = bool(force_omit_query or info.get("omit_query"))
                t_args = info.get("args") if isinstance(info.get("args"), dict) else {}
                ft = t_args.get("focus_terms") if isinstance(t_args.get("focus_terms"), list) else []
                state.telemetry.record({
                    "client": "assistant",
                    "mode": "agent_tool",
                    "principal_uid": "console-admin",
                    "vault_id": str(info.get("vault_id") or ""),
                    "tool": str(info.get("tool") or ""),
                    "query": "" if omit_row else str(t_args.get("question") or t_args.get("query") or t_args.get("source") or ""),
                    "omit_query": omit_row,
                    "focus_terms": [] if omit_row else ft,
                    "expanded_terms": [],
                    "missing_concepts": [],
                    "hit_sources": [],
                    "primary_count": int(info.get("hits_count") or 0),
                    "elapsed_ms": float(info.get("elapsed_ms") or 0.0),
                    "is_error": bool(info.get("error")),
                    "error_text": str(info.get("error") or "")[:300],
                })

            def _local_search(vid: str, query: str, k: int, kind: str | None) -> dict[str, Any]:
                svc = local_services[vid]
                args: dict[str, Any] = {"query": query, "k": int(k)}
                if kind:
                    args["kind"] = kind
                if force_omit_query or is_private_vault(svc.cfg, vault_id=vid, config_dir=state.config_dir):
                    args["omit_query"] = True
                return svc.tool_search(args, principal=Principal(uid="console-admin", groups=("admin",)))

            def _remote_search(
                vid: str,
                query: str,
                k: int,
                kind: str | None,
                omit_q: bool,
                ctok: CancelToken,
            ) -> dict[str, Any]:
                rb = remote_bindings[vid]
                payload: dict[str, Any] = {
                    "vault": rb["remote_vault_id"],
                    "query": query,
                    "k": int(k),
                }
                if kind:
                    payload["kind"] = kind
                if omit_q:
                    payload["omit_query"] = True
                return _http_json_request_cancellable(
                    f"{rb['gateway_url']}/v1/search",
                    method="POST",
                    token=rb["token"],
                    payload=payload,
                    connect_timeout=3.0,
                    read_timeout=12.0,
                    cancel_token=ctok,
                )

            def _local_visual(vid: str, source: str, asset: str | None, page_num: int | None) -> Any:
                svc = local_services.get(vid)
                if svc is None:
                    return {"error": f"本地知识库 '{vid}' 未授权或不可用"}
                st_c, info = state._resolve_assistant_local_file(vault_id=vid, source=source)
                if st_c == 200 and info.get("kind") == "pdf" and page_num is not None:
                    return {
                        "pdf_path": str(info["path"]),
                        "asset": asset or f"page-{int(page_num) + 1:03d}.png",
                        "page_num": int(page_num),
                    }
                res, _is_err_vis = svc.tool_inspect_visual(
                    {"source": source, "asset": asset or ""},
                    principal=Principal(uid="console-admin", groups=("admin",)),
                )
                return res

            def _remote_visual(
                vid: str,
                source: str,
                asset: str | None,
                page_num: int | None,
                omit_q: bool,
                ctok: CancelToken,
            ) -> Any:
                rb = remote_bindings[vid]
                payload: dict[str, Any] = {"source": source}
                if asset:
                    payload["asset"] = asset
                elif page_num is not None:
                    payload["asset"] = f"page-{int(page_num) + 1:03d}.png"
                if omit_q:
                    payload["omit_query"] = True
                client = RemoteVaultClient(token_resolver=lambda _vid: "")
                ref = RemoteVaultRef(
                    vault_id=vid,
                    gateway_url=str(rb["gateway_url"]),
                    remote_vault_id=str(rb["remote_vault_id"]),
                )
                res, _is_err_vis = client.inspect_visual(
                    ref,
                    payload,
                    cancel_token=ctok,
                    token_override=str(rb["token"]),
                )
                return res

            def _office_inspect_cb(args: dict[str, Any]) -> dict[str, Any]:
                max_rows = max(1, min(200, int(args.get("max_rows") or 50)))
                aid = str(args.get("artifact_id") or "").strip()
                if aid:
                    art_path = state.workspaces.get_artifact_path(ws_id, aid)
                    if art_path is None:
                        return {"error": f"工作区未找到产物 '{aid}'"}
                    res = inspect_office_file(art_path, max_rows=max_rows)
                else:
                    vid = str(args.get("vault") or "").strip()
                    source = str(args.get("source") or "").strip()
                    if vid not in local_services:
                        return {"error": f"仅支持读取已授权本地库的 Office 原件（{vid}）"}
                    st_c, info = state._resolve_assistant_local_file(vault_id=vid, source=source)
                    if st_c != 200:
                        return {"error": str(info.get("error") or "无权访问原文件")}
                    fpath = Path(info["path"])
                    if fpath.suffix.lower() not in {".docx", ".xlsx", ".pptx"}:
                        return {"error": f"不支持的 Office 文件格式 '{fpath.suffix}'"}
                    vcfg = info["cfg"]
                    allowed_roots = [vcfg.root, *(rt_p for _, rt_p in vcfg.iter_source_roots())]
                    sandbox_copy = state.workspaces.copy_source_to_sandbox(
                        ws_id, fpath, allowed_roots=allowed_roots
                    )
                    res = inspect_office_file(sandbox_copy, max_rows=max_rows)

                req_sheet = str(args.get("sheet") or "").strip()
                if req_sheet and res.get("format") == "xlsx":
                    filtered = [s for s in (res.get("sheets") or []) if s.get("name") == req_sheet]
                    if filtered:
                        res = {**res, "sheets": filtered, "sheet_count": len(filtered)}
                return res

            def _doc_draft_cb(args: dict[str, Any]) -> dict[str, Any]:
                cur_ir = state.workspaces.read_ir(ws_id)
                base_rev = int(args["base_rev"]) if args.get("base_rev") is not None else int(cur_ir.get("rev") or 0)
                title = str(args.get("title") or "").strip()
                content = str(args.get("content") or "").strip()
                raw_blocks = args.get("blocks")
                blocks = (
                    list(raw_blocks)
                    if isinstance(raw_blocks, list) and raw_blocks
                    else _markdown_to_doc_ir_blocks(content)
                )
                try:
                    updated = state.workspaces.write_ir(
                        ws_id,
                        base_rev=base_rev,
                        blocks=blocks,
                        title=title,
                        pending_hunks=[],
                    )
                except WorkspaceConflictError as exc:
                    return {"error": str(exc), "code": 409, "latest_rev": exc.latest_rev}
                eff_content = content or state._blocks_to_markdown(updated.get("title") or "", updated.get("blocks") or [])
                return {
                    "artifact": {
                        "kind": "doc_draft",
                        "ws_id": ws_id,
                        "rev": updated["rev"],
                        "title": updated["title"],
                        "content": eff_content,
                        "blocks": updated["blocks"],
                        "pending_hunks": updated.get("pending_hunks") or [],
                    },
                    "tool_text": f"工作台草稿已更新 (rev={updated['rev']}, blocks={len(updated['blocks'])})。",
                }

            def _doc_patch_cb(args: dict[str, Any]) -> dict[str, Any]:
                cur_ir = state.workspaces.read_ir(ws_id)
                base_rev = int(args["base_rev"]) if args.get("base_rev") is not None else int(cur_ir.get("rev") or 0)
                bid = str(args.get("block_id") or "").strip()
                op = str(args.get("op") or "").strip().lower()
                content = str(args.get("content") or "")
                expected_text = args.get("expected_text")

                cur_blocks = list(cur_ir.get("blocks") or [])
                target_idx = next((i for i, b in enumerate(cur_blocks) if b.get("block_id") == bid), None)
                if target_idx is None:
                    return {"error": f"未找到目标块 '{bid}'"}
                target_blk = dict(cur_blocks[target_idx])
                if expected_text is not None and str(expected_text) not in str(target_blk.get("text") or ""):
                    return {"error": "expected_text 锚点与当前块内容不匹配，请先查看最新工作区内容"}

                new_hunks: list[dict[str, Any]] = []
                if op == "replace":
                    after_blk = dict(target_blk)
                    after_blk["text"] = content
                    new_hunks.append({
                        "op": "replace",
                        "block_id": bid,
                        "anchor_block_id": bid,
                        "index": target_idx,
                        "before": target_blk,
                        "after": after_blk,
                    })
                elif op == "delete":
                    new_hunks.append({
                        "op": "delete",
                        "block_id": bid,
                        "anchor_block_id": bid,
                        "index": target_idx,
                        "before": target_blk,
                        "after": None,
                    })
                elif op == "insert_after":
                    parsed_ins = _markdown_to_doc_ir_blocks(content) if content.strip() else []
                    if not parsed_ins:
                        parsed_ins = [{"type": "paragraph", "text": content}]
                    anchor = bid
                    for off, pblk in enumerate(parsed_ins):
                        new_bid = f"blk_{secrets.token_hex(6)}"
                        ins_blk = {**pblk, "block_id": new_bid}
                        new_hunks.append({
                            "op": "insert",
                            "block_id": new_bid,
                            "anchor_block_id": anchor,
                            "index": target_idx + 1 + off,
                            "before": None,
                            "after": ins_blk,
                        })
                        anchor = new_bid
                else:
                    return {"error": f"不支持的 doc_patch 操作 '{op}'"}

                try:
                    staged = state.workspaces.stage_diff_hunks(ws_id, base_rev=base_rev, hunks=new_hunks)
                except WorkspaceConflictError as exc:
                    return {"error": str(exc), "code": 409, "latest_rev": exc.latest_rev}
                all_pending = list(staged.get("pending_hunks") or [])
                staged_hunks = all_pending[-len(new_hunks):]
                return {
                    "artifact": {
                        "kind": "doc_patch",
                        "ws_id": ws_id,
                        "rev": staged["rev"],
                        "title": staged.get("title") or "",
                        "blocks": staged.get("blocks") or [],
                        "pending_hunks": all_pending,
                        "hunk": staged_hunks[0],
                        "hunks": staged_hunks,
                    },
                    "tool_text": f"已暂存块级修改建议 hunk_id={staged_hunks[0]['hunk_id']} (op={op}, rev={staged['rev']})。",
                }

            def _office_build_cb(args: dict[str, Any]) -> dict[str, Any]:
                cur_ir = state.workspaces.read_ir(ws_id)
                cur_rev = int(cur_ir.get("rev") or 0)
                if args.get("base_rev") is not None and int(args["base_rev"]) != cur_rev:
                    return {
                        "error": f"工作区版本冲突: expected base_rev={args['base_rev']}, latest rev={cur_rev}",
                        "code": 409,
                        "latest_rev": cur_rev,
                    }
                fmt = str(args.get("format") or "").strip().lower()
                title = str(args.get("title") or "").strip()
                content = str(args.get("content") or "").strip()
                sandbox_copy: Path | None = None
                src_ref = str(args.get("source") or "").strip()
                if src_ref:
                    vid = str(args.get("vault") or "").strip()
                    if vid not in local_services:
                        return {"error": f"引用库原件时必须指定已授权本地库 vault（{vid}）"}
                    st_c, info = state._resolve_assistant_local_file(vault_id=vid, source=src_ref)
                    if st_c != 200:
                        return {"error": str(info.get("error") or "无权访问原文件")}
                    vcfg = info["cfg"]
                    allowed_roots = [vcfg.root, *(rt_p for _, rt_p in vcfg.iter_source_roots())]
                    sandbox_copy = state.workspaces.copy_source_to_sandbox(
                        ws_id, info["path"], allowed_roots=allowed_roots
                    )

                cits_now, _ = pool.snapshot()
                if fmt == "docx":
                    sections = args.get("sections")
                    docx_blocks: list[dict[str, Any]] | None = None
                    md_body = content
                    if isinstance(sections, list) and sections:
                        docx_blocks = []
                        for sec in sections:
                            if isinstance(sec, dict):
                                stitle = str(sec.get("heading") or sec.get("title") or "").strip()
                                stext = str(sec.get("content") or sec.get("text") or "").strip()
                                if stitle:
                                    docx_blocks.append({
                                        "type": "heading",
                                        "level": int(sec.get("level") or 2),
                                        "text": stitle,
                                    })
                                if isinstance(sec.get("rows"), list):
                                    docx_blocks.append({"type": "table", "rows": sec["rows"]})
                                elif stext:
                                    docx_blocks.append({"type": "paragraph", "text": stext})
                    if sandbox_copy is not None and sandbox_copy.suffix.lower() == ".docx" and not md_body and not docx_blocks:
                        raw_bytes = sandbox_copy.read_bytes()
                    else:
                        raw_bytes = build_docx(
                            title=title,
                            markdown=md_body,
                            blocks=docx_blocks,
                            citations=cits_now,
                            include_report_header=True,
                        )
                elif fmt == "xlsx":
                    sheets = args.get("sheets")
                    if sandbox_copy is not None and sandbox_copy.suffix.lower() == ".xlsx" and not sheets and not content:
                        raw_bytes = sandbox_copy.read_bytes()
                    else:
                        eff_sheets = (
                            list(sheets)
                            if isinstance(sheets, list) and sheets
                            else state._markdown_tables_to_sheets(title, content)
                        )
                        raw_bytes = build_xlsx(sheets=eff_sheets)
                elif fmt == "pptx":
                    slides = args.get("slides")
                    tpl_aid = str(args.get("template_artifact_id") or "").strip()
                    template_bytes: bytes | None = None
                    if sandbox_copy is not None:
                        sb_ext = sandbox_copy.suffix.lower()
                        if sb_ext == ".pptx" and not slides and not content:
                            raw_bytes = sandbox_copy.read_bytes()
                        elif sb_ext in {".pptx", ".potx"}:
                            template_bytes = sandbox_copy.read_bytes()
                            eff_slides = (
                                list(slides)
                                if isinstance(slides, list) and slides
                                else state._markdown_to_slides(title, content)
                            )
                            raw_bytes = build_pptx(
                                slides=eff_slides,
                                title=title,
                                template_bytes=template_bytes,
                            )
                        else:
                            return {"error": f"PPTX 母版仅支持 .pptx 或 .potx 原件（当前为 '{sb_ext or '未知'}'）"}
                    elif tpl_aid:
                        tpl_path = state.workspaces.get_artifact_path(ws_id, tpl_aid, ext="pptx")
                        if tpl_path is None:
                            return {"error": f"当前工作区未找到母版产物 '{tpl_aid}'"}
                        template_bytes = tpl_path.read_bytes()
                        eff_slides = (
                            list(slides)
                            if isinstance(slides, list) and slides
                            else state._markdown_to_slides(title, content)
                        )
                        raw_bytes = build_pptx(
                            slides=eff_slides,
                            title=title,
                            template_bytes=template_bytes,
                        )
                    else:
                        eff_slides = (
                            list(slides)
                            if isinstance(slides, list) and slides
                            else state._markdown_to_slides(title, content)
                        )
                        raw_bytes = build_pptx(slides=eff_slides, title=title)
                else:
                    return {"error": f"不支持的 Office 格式 '{fmt}'"}

                aid = f"art_{secrets.token_hex(4)}"
                art_path = state.workspaces.save_artifact(ws_id, aid=aid, ext=fmt, data=raw_bytes, rev=cur_rev)
                meta_p = art_path.parent / f"{aid}.meta.json"
                if meta_p.is_file():
                    try:
                        m_obj = json.loads(meta_p.read_text(encoding="utf-8"))
                        if isinstance(m_obj, dict):
                            m_obj["title"] = title
                            _atomic_write_json(meta_p, m_obj, private_mode=True)
                    except (OSError, ValueError):
                        pass
                inspect_data = inspect_office_file(art_path)
                return {
                    "artifact": {
                        "kind": "office_build",
                        "artifact_id": aid,
                        "aid": aid,
                        "format": fmt,
                        "ext": fmt,
                        "title": title,
                        "ws_id": ws_id,
                        "rev": cur_rev,
                        "bytes": len(raw_bytes),
                        "inspect": inspect_data,
                    },
                    "tool_text": f"已构建 {fmt.upper()} 产物 artifact_id={aid}（{len(raw_bytes)} 字节）。",
                }

            def _office_patch_cb(args: dict[str, Any]) -> dict[str, Any]:
                cur_ir = state.workspaces.read_ir(ws_id)
                cur_rev = int(cur_ir.get("rev") or 0)
                if args.get("base_rev") is not None and int(args["base_rev"]) != cur_rev:
                    return {
                        "error": f"工作区版本冲突: expected base_rev={args['base_rev']}, latest rev={cur_rev}",
                        "code": 409,
                        "latest_rev": cur_rev,
                    }
                aid = str(args.get("artifact_id") or "").strip()
                ops = args.get("operations")
                if not isinstance(ops, list) or not ops:
                    return {"error": "office_patch 缺少 operations"}
                art_path = state.workspaces.get_artifact_path(ws_id, aid)
                if art_path is None:
                    return {"error": f"工作区未找到产物 '{aid}'"}
                ext = art_path.suffix.lstrip(".").lower()
                prev_meta: dict[str, Any] = {}
                meta_p = art_path.parent / f"{aid}.meta.json"
                if meta_p.is_file():
                    try:
                        loaded = json.loads(meta_p.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict):
                            prev_meta = loaded
                    except (OSError, ValueError):
                        pass
                next_art_rev = max(int(prev_meta.get("rev") or 0) + 1, cur_rev + 1)
                try:
                    patched_bytes = OOXMLPatchEngine.patch_bytes(art_path.read_bytes(), ext, ops)
                except (FormulaProtectionError, PatchTargetNotFoundError, ValueError) as exc:
                    return {"error": str(exc)}
                state.workspaces.save_artifact(ws_id, aid=aid, ext=ext, data=patched_bytes, rev=next_art_rev)
                if prev_meta.get("title") and meta_p.is_file():
                    try:
                        m_obj = json.loads(meta_p.read_text(encoding="utf-8"))
                        if isinstance(m_obj, dict):
                            m_obj["title"] = prev_meta["title"]
                            _atomic_write_json(meta_p, m_obj, private_mode=True)
                    except (OSError, ValueError):
                        pass
                inspect_data = inspect_office_file(art_path)
                return {
                    "artifact": {
                        "kind": "office_patch",
                        "artifact_id": aid,
                        "aid": aid,
                        "format": ext,
                        "ext": ext,
                        "title": str(prev_meta.get("title") or aid),
                        "ws_id": ws_id,
                        "rev": next_art_rev,
                        "bytes": len(patched_bytes),
                        "inspect": inspect_data,
                    },
                    "tool_text": f"已保样式更新 {ext.upper()} 产物 artifact_id={aid}（rev={next_art_rev}，{len(patched_bytes)} 字节）。",
                }

            executor = AgentToolExecutor(
                pool=pool,
                vault_meta={m["id"]: m for m in effective_metas},
                force_omit_query=force_omit_query,
                session_is_sensitive=session_is_sensitive,
                supports_vision=rt_supports_vision,
                vlm_ready=rt_vlm_ready,
                effective_vlm_base_url=eff_vlm_base_url,
                vlm_provider=vlm_prov_for_exec,
                vlm_config=vlm_cfg_for_exec,
                local_context_fn=_local_ctx,
                remote_context_fn=_remote_ctx,
                local_read_fn=_local_read,
                remote_read_fn=_remote_read,
                local_search_fn=_local_search,
                remote_search_fn=_remote_search,
                local_errata_fn=lambda vid, src: _collect_local_errata_for_source(local_services[vid], src),
                local_visual_fn=_local_visual,
                remote_visual_fn=_remote_visual,
                main_llm_base_url=str(rt.get("base_url") or "").strip().rstrip("/"),
                office_inspect_fn=_office_inspect_cb,
                doc_draft_fn=_doc_draft_cb,
                doc_patch_fn=_doc_patch_cb,
                office_build_fn=_office_build_cb,
                office_patch_fn=_office_patch_cb,
                dingtalk_live_fn=state.execute_dingtalk_live_tool if use_dingtalk_live else None,
                dingtalk_profile_label=f"钉钉实时（{dingtalk_profile_label}）" if dingtalk_profile_label else "钉钉实时",
                on_tool_telemetry=_on_tool_tel,
            )

            started = time.monotonic()
            delta_buf: list[str] = []
            latest_citations: list[dict[str, Any]] = []
            done_kept_cits: list[dict[str, Any]] | None = None
            channel = "none"
            retrieval_mode = ""
            final_status = "error"
            is_err = False
            err_txt = ""
            client_disconnected = False

            ask_mode = str(body.get("mode") or "fast").strip().lower()
            if ask_mode not in {"fast", "deep_research"}:
                ask_mode = "fast"
            raw_research_plan = body.get("research_plan") if isinstance(body.get("research_plan"), dict) else None

            try:
                _send_sse_headers()
                meta_ev_payload: dict[str, Any] = {
                    "conv_id": eff_conv_id,
                    "turn_id": turn_id,
                    "incognito": session_is_sensitive,
                    "vault_ids": effective_vids,
                    "excluded_vaults": excluded_vaults,
                    "mode": ask_mode,
                    "workspace_id": ws_id,
                }
                if ws_is_ephemeral:
                    meta_ev_payload["ephemeral_ws_id"] = ws_id
                _write_sse("meta", meta_ev_payload)

                remote_visual_allowed_ids = [
                    m["id"]
                    for m in effective_metas
                    if m.get("kind") == "remote" and m.get("supports_visual") and m.get("remote_visual_allowed")
                ]
                stream_iter = (
                    deep_research_answer(
                        question=q_str,
                        vault_catalog=vault_catalog,
                        execute_tool=executor.execute,
                        prepare_tool=executor.prepare_call,
                        commit_tool=executor.commit_call,
                        fallback_retrieve_all=executor.fallback_retrieve_all,
                        get_evidence_snapshot=pool.snapshot,
                        history=hist_payload,
                        research_plan=raw_research_plan,
                        llm_runtime=rt,
                        cancel_token=cancel_token,
                        check_cancelled=_is_client_closed,
                        stream_read_timeout=state._assistant_stream_timeout,
                        plain_read_timeout=state._assistant_plain_timeout,
                        total_timeout_sec=max(state._assistant_total_timeout, 180.0),
                    )
                    if ask_mode == "deep_research"
                    else agent_answer(
                        question=q_str,
                        vault_catalog=vault_catalog,
                        execute_tool=executor.execute,
                        prepare_tool=executor.prepare_call,
                        commit_tool=executor.commit_call,
                        fallback_retrieve_all=executor.fallback_retrieve_all,
                        get_evidence_snapshot=pool.snapshot,
                        history=hist_payload,
                        llm_runtime=rt,
                        cancel_token=cancel_token,
                        check_cancelled=_is_client_closed,
                        tool_support_cache=state._tool_support_cache,
                        stream_read_timeout=state._assistant_stream_timeout,
                        plain_read_timeout=state._assistant_plain_timeout,
                        total_timeout_sec=state._assistant_total_timeout,
                        workbench_active=workbench_active,
                        visual_ready=turn_visual_ready,
                        has_local_vault=bool(local_services),
                        has_visual_vault=bool(local_services or remote_visual_allowed_ids),
                        explicit_visual_focus=explicit_visual_focus,
                        dingtalk_live_ready=use_dingtalk_live,
                    )
                )
                for ev_name, payload in stream_iter:
                    if ev_name == "tool":
                        if isinstance(payload, dict) and str(payload.get("status") or "") not in {"running", "note"}:
                            tool_trace.append(payload)
                        _write_sse("tool", payload)
                    elif ev_name == "evidence":
                        if isinstance(payload, dict) and isinstance(payload.get("citations"), list):
                            latest_citations = [c for c in payload["citations"] if isinstance(c, dict)]
                        _write_sse("evidence", payload)
                    elif ev_name == "artifact":
                        art_out = dict(payload) if isinstance(payload, dict) else {"value": payload}
                        # Persist forced_draft artifacts from agent_forced into the workspace IR
                        if str(art_out.get("status") or "").startswith("forced_draft") and "rev" not in art_out:
                            try:
                                cur_ir_f = state.workspaces.read_ir(ws_id)
                                saved_ir = state.workspaces.write_ir(
                                    ws_id,
                                    base_rev=int(cur_ir_f.get("rev") or 0),
                                    blocks=art_out.get("blocks") or [],
                                    title=str(art_out.get("title") or ""),
                                    pending_hunks=[],
                                )
                                art_out["ws_id"] = ws_id
                                art_out["rev"] = saved_ir["rev"]
                                art_out["blocks"] = saved_ir["blocks"]
                            except Exception:
                                pass
                        _write_sse("artifact", art_out)
                        hunks_to_emit = (
                            art_out.get("hunks")
                            if isinstance(art_out.get("hunks"), list)
                            else ([art_out["hunk"]] if isinstance(art_out.get("hunk"), dict) else [])
                        )
                        for h_item in hunks_to_emit:
                            if isinstance(h_item, dict):
                                _write_sse("diff_hunk", {
                                    "ws_id": ws_id,
                                    "rev": art_out.get("rev"),
                                    **h_item,
                                })
                    elif ev_name == "thinking":
                        _write_sse("thinking", {"thinking": bool(payload)})
                    elif ev_name == "delta":
                        s_delta = str(payload)
                        delta_buf.append(s_delta)
                        _write_sse("delta", {"text": s_delta})
                    elif ev_name == "reset_delta":
                        delta_buf.clear()
                        _write_sse("reset_delta", {})
                    elif ev_name == "ping":
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                    elif ev_name == "done":
                        final_status = "done"
                        out_done = dict(payload) if isinstance(payload, dict) else {}
                        raw_kept = out_done.pop("kept_citations", None)
                        if isinstance(raw_kept, list):
                            done_kept_cits = [c for c in raw_kept if isinstance(c, dict)]
                        channel = str(out_done.get("channel") or "stream")
                        retrieval_mode = str(out_done.get("retrieval_mode") or "")
                        try:
                            state.workspaces.save_evidence_pool(ws_id, pool)
                        except Exception:
                            pass
                        try:
                            final_ws_rev = int(state.workspaces.read_ir(ws_id).get("rev") or 0)
                        except Exception:
                            final_ws_rev = 0
                        snap_cits_done, _ = pool.snapshot()
                        out_done.update({
                            "conv_id": eff_conv_id,
                            "turn_id": turn_id,
                            "incognito": session_is_sensitive,
                            "excluded_vaults": excluded_vaults,
                            "workspace_id": ws_id,
                            "workspace_rev": final_ws_rev,
                        })
                        if ws_is_ephemeral:
                            out_done["ephemeral_ws_id"] = ws_id
                        if "visual_candidates" not in out_done:
                            vis_cits = (
                                latest_citations
                                if retrieval_mode == "no_retrieval_followup"
                                else (done_kept_cits or snap_cits_done)
                            )
                            out_done["visual_candidates"] = _extract_visual_candidates(vis_cits)
                        _write_sse("done", out_done)
                    elif ev_name == "error":
                        is_err = True
                        err_obj = payload if isinstance(payload, dict) else {"code": "error", "error": str(payload or "生成失败")}
                        ecode = str(err_obj.get("code") or "error")
                        err_txt = str(err_obj.get("error") or "生成失败")
                        final_status = "cancelled" if ecode in {"cancelled", "replaced"} else ("timeout" if ecode == "timeout" else "error")
                        _write_sse("error", err_obj)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                client_disconnected = True
                is_err = True
                final_status = "cancelled"
                err_txt = "客户端断开连接"
                cancel_token.cancel(reason="user")
            except Exception as exc:
                is_err = True
                err_txt = str(exc) or "问答内部异常"
                final_status = "cancelled" if cancel_token.is_cancelled else "error"
                cancel_token.cancel(reason="user")
                if not client_disconnected:
                    try:
                        _write_sse("error", {"code": "internal_error", "error": err_txt})
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        pass
            finally:
                elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
                cancel_token.cancel(reason="user")
                _cleanup_early()
                self.close_connection = True
                try:
                    state.workspaces.save_evidence_pool(ws_id, pool)
                except Exception:
                    pass
                snap_cits, _ = pool.snapshot() if not session_is_sensitive else ([], "")
                if retrieval_mode == "no_retrieval_followup":
                    effective_cits = latest_citations if latest_citations else []
                else:
                    effective_cits = done_kept_cits if done_kept_cits is not None else (snap_cits or latest_citations)
                if not session_is_sensitive and eff_conv_id and turn_id:
                    save_cits = effective_cits
                    state.conversations.finish_turn(
                        conv_id=eff_conv_id,
                        turn_id=turn_id,
                        answer="".join(delta_buf),
                        status=final_status,
                        retrieval_mode=retrieval_mode,
                        tool_trace=tool_trace,
                        citations=save_cits,
                        error=err_txt,
                        elapsed_ms=elapsed_ms,
                    )
                state.telemetry.record({
                    "client": "assistant",
                    "mode": channel,
                    "principal_uid": "console-admin",
                    "vault_id": ",".join(effective_vids)[:120],
                    "tool": "assistant_agent_ask",
                    "query": "" if session_is_sensitive else q_str,
                    "omit_query": session_is_sensitive,
                    "route": retrieval_mode,
                    "elapsed_ms": elapsed_ms,
                    "wiki_count": 0,
                    "primary_count": len(effective_cits),
                    "memory_count": 0,
                    "acl_filtered_count": 0,
                    "missing_concepts": [],
                    "hit_sources": [],
                    "is_error": is_err,
                    "error_text": err_txt[:300],
                })

        def _handle_assistant_research_plan(self, *, body: dict[str, Any]) -> None:
            ctx = self._prepare_assistant_pool_context(body, register_conv_turn=False)
            if ctx is None:
                return
            cancel_token = ctx["cancel_token"]
            _cleanup_early = ctx["cleanup_early"]
            _is_client_closed = ctx["is_client_closed"]
            try:
                if cancel_token.is_cancelled or _is_client_closed():
                    if not cancel_token.is_cancelled:
                        cancel_token.cancel(reason="user")
                    self._send_json(
                        499,
                        _cancel_error_payload(cancel_token.cancel_reason, state._assistant_total_timeout),
                    )
                    return
                plan = generate_research_plan(
                    question=ctx["q_str"],
                    vault_catalog=ctx["vault_catalog"],
                    llm_runtime=ctx["rt"],
                    cancel_token=cancel_token,
                    stream_read_timeout=state._assistant_stream_timeout,
                    plain_read_timeout=state._assistant_plain_timeout,
                )
                self._send_json(
                    200,
                    {
                        "title": plan["title"],
                        "outline": plan["outline"],
                        "sub_questions": plan["sub_questions"],
                        "vault_ids": ctx["effective_vids"],
                        "excluded_vaults": ctx["excluded_vaults"],
                        "incognito": ctx["session_is_sensitive"],
                    },
                )
            except AssistantCancelled as exc:
                self._send_json(
                    499,
                    _cancel_error_payload(cancel_token.cancel_reason or str(exc), state._assistant_total_timeout),
                )
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(502, {"error": str(exc) or "生成研究规划失败"})
            finally:
                _cleanup_early()

        def _check_assistant_guard(self) -> bool:
            if state.is_assistant_disabled():
                self._send_json(404, {"error": "Assistant feature is disabled"})
                return False
            return True

        def _is_remote_http_client(self) -> bool:
            client_ip = ""
            if isinstance(self.client_address, tuple) and self.client_address:
                client_ip = str(self.client_address[0] or "")
            return _is_remote_dws_client(
                client_ip=client_ip,
                host=str(self.headers.get("Host") or ""),
                forwarded_for=str(self.headers.get("X-Forwarded-For") or ""),
                forwarded_proto=str(self.headers.get("X-Forwarded-Proto") or ""),
            )

        def _inspect_clients_enriched(
            self,
            vaults: list[dict[str, Any]] | None = None,
        ) -> list[dict[str, Any]]:
            vault_list = vaults if vaults is not None else state.list_vaults_detailed()
            active_vaults = [
                v for v in vault_list if not (v.get("kind") == "remote" and (v.get("disconnected") or v.get("access_revoked")))
            ]
            vault_by_id = {v["id"]: v for v in active_vaults}
            cur_topo = state.get_client_mcp_topology()
            clients = inspect_all_clients(home=state.client_home)
            for c in clients:
                cfg_srvs = c["configured_servers"]
                hub_configured = any(s.get("mode") == "hub" for s in cfg_srvs.values())
                has_legacy_stdio = any(s.get("mode") == "stdio" for s in cfg_srvs.values())
                matched = 0
                for vid, vinfo in vault_by_id.items():
                    srv_cfg = cfg_srvs.get(vid)
                    if not srv_cfg:
                        continue
                    if vinfo.get("kind") == "remote":
                        if str(srv_cfg.get("url") or "").rstrip("/") == str(vinfo.get("mcp_url") or "").rstrip("/"):
                            matched += 1
                    else:
                        vp = str(srv_cfg.get("vault_path") or "")
                        if not vp or Path(vp).resolve() == Path(vinfo["path"]).resolve():
                            matched += 1
                if not active_vaults:
                    c["sync_status"] = "idle"
                elif hub_configured:
                    matched = len(active_vaults)
                    c["sync_status"] = "synced" if (cur_topo == "hub" and not has_legacy_stdio) else "partial"
                elif matched == len(active_vaults):
                    c["sync_status"] = "partial" if cur_topo == "hub" else "synced"
                elif matched > 0:
                    c["sync_status"] = "partial"
                else:
                    c["sync_status"] = "unconfigured"
                c["hub_configured"] = hub_configured
                c["matched_count"] = matched
                c["total_vaults"] = len(active_vaults)
                c["memory_configured"] = any(s.get("mode") == "memory" for s in cfg_srvs.values())
            return clients

        def _build_overview(self, *, skip_remote_probe: bool = False) -> dict[str, Any]:
            vaults = state.list_vaults_detailed(skip_remote_probe=skip_remote_probe)
            clients = self._inspect_clients_enriched(vaults)

            cmd, base_args = resolve_wctx_command()
            return {
                "version": __version__,
                "config_dir": str(state.config_dir),
                "vaults_dir": str(state.vaults_dir),
                "tokens_file": str(state.tokens_file),
                "gateway_base_url": self._gateway_base_url(),
                "lan_gateway": state.get_lan_gateway_status(),
                "llm_compiler": state.get_llm_compiler_status(),
                "memory_mcp_enabled": state.get_memory_mcp_enabled(),
                "client_mcp_topology": state.get_client_mcp_topology(),
                "mcp_engine_status": state.get_mcp_engine_status(),
                "wctx_command": " ".join([cmd, *base_args]),
                "vaults": vaults,
                "tokens": state.list_tokens_public(),
                "acl": state.get_acl_rules(),
                "group_vaults": state.get_group_vaults(),
                "ip_policy": state.get_ip_policy(),
                "clients": clients,
            }

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = parse_qs(parsed.query)

            if path == "/auth/logout":
                self._revoke_current_cookie()
                self._send_redirect("/", clear_cookie=True)
                return

            if path == "/auth/login":
                if not self._is_allowed_host():
                    self._send_json(403, {"error": "Disallowed Host header"})
                    return
                auth_st, _ = self._remote_auth_state()
                if auth_st == "authenticated":
                    self._send_redirect("/")
                    return
                if auth_st == "must_change_password":
                    self._send_redirect("/auth/change-password")
                    return
                self._send_html(
                    200,
                    _render_remote_login_html(
                        show_default_hint=state.admin_auth.is_must_change_password(),
                        prefill_username=state.admin_auth.get_username(),
                    ),
                )
                return

            if path == "/auth/change-password":
                if not self._is_allowed_host():
                    self._send_json(403, {"error": "Disallowed Host header"})
                    return
                auth_st, meta = self._remote_auth_state()
                if auth_st in {"must_change_password", "authenticated"} and meta.get("jti"):
                    f_csrf = state.admin_auth.mint_form_csrf(meta["jti"])
                    self._send_html(
                        200,
                        _render_force_password_change_html(
                            username=meta.get("username") or state.admin_auth.get_username(),
                            form_csrf=f_csrf,
                        ),
                    )
                    return
                self._send_redirect("/")
                return

            if path in {"/", "/index.html"}:
                if not self._is_allowed_host():
                    self._send_json(403, {"error": "Disallowed Host header"})
                    return
                url_tok = (qs.get("token") or [""])[0].strip()
                if url_tok:
                    tok_hash = _verify_admin_token(url_tok)
                    if tok_hash is not None:
                        sid = _mint_session(tok_hash)
                        self._send_redirect("/", cookie_val=sid)
                        return
                    self._send_html(
                        401,
                        _render_remote_login_html(
                            "访问令牌无效或权限不足",
                            show_default_hint=state.admin_auth.is_must_change_password(),
                            prefill_username=state.admin_auth.get_username(),
                        ),
                    )
                    return
                if self._render_remote_gate_page():
                    return
                self._serve_ui_index()
                return

            if path == "/api/bootstrap":
                if not self._is_allowed_host():
                    self._send_json(403, {"error": "Disallowed Host header"})
                    return
                if self._deny_remote_api():
                    return
                origin = (self.headers.get("Origin") or "").strip()
                if origin and not self._cors_origin():
                    self._send_json(403, {"error": "Cross-origin bootstrap request blocked"})
                    return
                self._send_json(200, self._bootstrap_payload())
                return

            if self.try_gateway_get(path):
                return

            if path == "/api/integrations/feishu/oauth/callback":
                if not self._is_allowed_host():
                    self._send_json(403, {"error": "Disallowed Host header"})
                    return
                st_param = (qs.get("state") or [""])[0].strip()
                code_param = (qs.get("code") or [""])[0].strip()
                err_param = (qs.get("error") or [""])[0].strip()
                if err_param or not code_param:
                    safe_err = _html.escape(err_param or "未收到飞书授权码")
                    self._send_html(
                        400,
                        f"<!doctype html><html><meta charset='utf-8'><title>飞书授权失败</title>"
                        f"<body style='font-family:sans-serif;padding:32px'><h2>飞书授权未完成</h2><p>{safe_err}</p></body></html>",
                    )
                    return
                try:
                    res_cb = state.complete_feishu_oauth(st_param, code_param)
                    uname = _html.escape(str(res_cb.get("user_name") or "飞书用户"))
                    self._send_html(
                        200,
                        f"<!doctype html><html><meta charset='utf-8'><title>飞书授权成功</title>"
                        f"<body style='font-family:sans-serif;padding:32px'><h2>飞书授权成功</h2>"
                        f"<p>已连接账号：{uname}。您可以关闭此窗口返回 wiki-context。</p>"
                        f"<script>setTimeout(()=>window.close(),1200)</script></body></html>",
                    )
                except Exception as exc:
                    safe_err = _html.escape(str(exc))
                    self._send_html(
                        400,
                        f"<!doctype html><html><meta charset='utf-8'><title>飞书授权失败</title>"
                        f"<body style='font-family:sans-serif;padding:32px'><h2>飞书授权失败</h2><p>{safe_err}</p></body></html>",
                    )
                return

            if path == "/api/logs/stream":
                if self._deny_remote_api():
                    return
                self._handle_logs_sse(qs)
                return

            if path.startswith("/api/"):
                if self._deny_remote_api():
                    return
                if not self._require_admin_csrf():
                    return
                if path.startswith("/api/assistant/") and not self._check_assistant_guard():
                    return
                try:
                    if path == "/api/overview":
                        skip_probe = (qs.get("skip_remote_probe") or ["0"])[0].strip().lower() in {"1", "true", "yes"}
                        self._send_json(200, self._build_overview(skip_remote_probe=skip_probe))
                        return
                    if path == "/api/update/check":
                        force = (qs.get("force") or ["0"])[0].strip().lower() in {"1", "true", "yes"}
                        try:
                            self._send_json(200, eff_updater.check(force=force))
                        except Exception as exc:
                            self._send_json(502, {"error": str(exc)})
                        return
                    if path == "/api/update/status":
                        self._send_json(200, eff_updater.get_status())
                        return
                    if path == "/api/doctor":
                        actual_port = self.server.server_address[1]  # type: ignore[attr-defined]
                        self._send_json(
                            200,
                            run_doctor(
                                config_dir=state.config_dir,
                                client_home=state.client_home,
                                ui_port=actual_port,
                            ),
                        )
                        return
                    if path == "/api/fs/list":
                        raw_p = (qs.get("path") or [""])[0]
                        self._send_json(200, state.browse_directory(raw_p))
                        return
                    if path.startswith("/api/jobs/"):
                        jid = path[len("/api/jobs/"):].strip("/")
                        self._send_json(200, state.get_job(jid))
                        return
                    if path == "/api/vaults/synonyms":
                        vid = (qs.get("vault_id") or [""])[0]
                        self._send_json(200, state.get_vault_synonyms(vid))
                        return
                    if path == "/api/vaults/compile-plan":
                        vid = (qs.get("vault_id") or [""])[0]
                        self._send_json(200, state.plan_vault_compile(vid))
                        return
                    if path == "/api/llm/config":
                        self._send_json(200, state.get_llm_compiler_status())
                        return
                    if path == "/api/assistant/config":
                        skip_probe = (qs.get("skip_remote_probe") or ["0"])[0].strip().lower() in {"1", "true", "yes"}
                        self._send_json(200, state.get_assistant_config(skip_remote_probe=skip_probe))
                        return
                    if path == "/api/assistant/history/list":
                        lim = int((qs.get("limit") or ["200"])[0] or 200)
                        q_filter = (qs.get("q") or [""])[0]
                        self._send_json(
                            200,
                            {"conversations": state.conversations.list_conversations(limit=lim, query=q_filter)},
                        )
                        return
                    if path == "/api/assistant/history/get":
                        cid = (qs.get("conv_id") or [""])[0]
                        doc = state.conversations.get_conversation(cid)
                        if doc is None:
                            self._send_json(404, {"error": f"未找到对话 '{cid}'"})
                            return
                        self._send_json(200, doc)
                        return
                    if path == "/api/assistant/visual-asset":
                        st_v, payload_v, mime_v = state.read_assistant_visual_asset(
                            vault_id=(qs.get("vault_id") or [""])[0],
                            source=(qs.get("source") or [""])[0],
                            asset=(qs.get("asset") or [""])[0],
                        )
                        if st_v == 200 and isinstance(payload_v, bytes):
                            self._send_bytes(
                                200,
                                payload_v,
                                mime_v or "image/png",
                                cache_control="private, max-age=300",
                                extra_headers={"X-Content-Type-Options": "nosniff"},
                            )
                            return
                        self._send_json(st_v, payload_v if isinstance(payload_v, dict) else {"error": "读取图片失败"})
                        return
                    if path == "/api/assistant/source-file":
                        st_sf, payload_sf, mime_sf, fname_sf = state.read_assistant_source_file(
                            vault_id=(qs.get("vault_id") or [""])[0],
                            source=(qs.get("source") or [""])[0],
                        )
                        if st_sf == 200 and isinstance(payload_sf, bytes):
                            disp_name = quote(fname_sf or "source", safe="")
                            self._send_bytes(
                                200,
                                payload_sf,
                                mime_sf or "application/octet-stream",
                                cache_control="private, max-age=300",
                                extra_headers={
                                    "X-Content-Type-Options": "nosniff",
                                    "Content-Disposition": f"inline; filename*=UTF-8''{disp_name}",
                                },
                            )
                            return
                        self._send_json(st_sf, payload_sf if isinstance(payload_sf, dict) else {"error": "读取原资料失败"})
                        return
                    if path == "/api/assistant/source-pdf-page":
                        raw_pnum = (qs.get("page_num") or ["0"])[0]
                        raw_dpi = (qs.get("dpi") or ["150"])[0]
                        try:
                            pnum_i = int(raw_pnum)
                        except ValueError:
                            self._send_json(400, {"error": "非法的 page_num 参数"})
                            return
                        try:
                            dpi_i = int(raw_dpi)
                        except ValueError:
                            dpi_i = 150
                        st_pp, payload_pp, mime_pp = state.render_assistant_pdf_page(
                            vault_id=(qs.get("vault_id") or [""])[0],
                            source=(qs.get("source") or [""])[0],
                            page_num=pnum_i,
                            dpi=dpi_i,
                        )
                        if st_pp == 200 and isinstance(payload_pp, bytes):
                            self._send_bytes(
                                200,
                                payload_pp,
                                mime_pp or "image/png",
                                cache_control="private, max-age=300",
                                extra_headers={"X-Content-Type-Options": "nosniff"},
                            )
                            return
                        self._send_json(st_pp, payload_pp if isinstance(payload_pp, dict) else {"error": "PDF 页面渲染失败"})
                        return
                    if path == "/api/assistant/rp-page-svg":
                        raw_pidx = (qs.get("page_idx") or ["0"])[0]
                        raw_ps = (qs.get("panel_states") or [""])[0].strip()
                        try:
                            pidx_i = int(raw_pidx)
                        except ValueError:
                            self._send_json(400, {"error": "非法的 page_idx 参数"})
                            return
                        panel_states_map: dict[str, int] = {}
                        if raw_ps:
                            try:
                                parsed_ps = json.loads(raw_ps)
                                if not isinstance(parsed_ps, dict) or len(parsed_ps) > 100:
                                    raise ValueError("panel_states must be a small JSON object")
                                for pk, pv in parsed_ps.items():
                                    panel_states_map[str(pk)] = max(0, int(pv))
                            except (ValueError, TypeError):
                                self._send_json(400, {"error": "非法的 panel_states 参数"})
                                return
                        vid_rp = (qs.get("vault_id") or [""])[0].strip()
                        src_rp = (qs.get("source") or [""])[0].strip()
                        st_rp, info_rp = state._resolve_assistant_local_file(vault_id=vid_rp, source=src_rp)
                        if st_rp != 200:
                            self._send_json(st_rp, info_rp)
                            return
                        if info_rp.get("kind") != "axure":
                            self._send_json(400, {"error": "目标文档不是 Axure RP (.rp) 文件"})
                            return
                        fpath_rp = Path(info_rp["path"])
                        try:
                            if is_private_vault(info_rp["cfg"], vault_id=vid_rp, config_dir=state.config_dir):
                                svg_text, _ = render_rp_page_svg_by_index(
                                    fpath_rp,
                                    pidx_i,
                                    panel_states=panel_states_map or None,
                                )
                                svg_bytes = svg_text.encode("utf-8")
                            else:
                                preview_ws = "src-preview"
                                state.workspaces.open_workspace(preview_ws)
                                norm_src_key = str(info_rp.get("norm_source") or src_rp)
                                src_aid = f"rp_{hashlib.sha256(f'{vid_rp}:{norm_src_key}'.encode('utf-8')).hexdigest()[:12]}"
                                try:
                                    src_rev = int(fpath_rp.stat().st_mtime_ns // 1_000_000)
                                except OSError:
                                    src_rev = 0
                                ws_dir = state.workspaces.get_workspace_dir(preview_ws)
                                cached_svg = render_rp_page_cached(
                                    fpath_rp,
                                    output_dir=ws_dir / "previews",
                                    aid=src_aid,
                                    rev=src_rev,
                                    page_idx=pidx_i,
                                    panel_states=panel_states_map or None,
                                )
                                svg_bytes = cached_svg.read_bytes()
                        except IndexError as exc:
                            self._send_json(404, {"error": str(exc)})
                            return
                        except Exception as exc:
                            self._send_json(500, {"error": f"RP 页面渲染失败：{exc}"})
                            return
                        self._send_bytes(
                            200,
                            svg_bytes,
                            "image/svg+xml; charset=utf-8",
                            cache_control="private, max-age=300",
                            extra_headers={
                                "X-Content-Type-Options": "nosniff",
                                "Content-Security-Policy": "default-src 'none'; img-src data:; style-src 'unsafe-inline'",
                            },
                        )
                        return
                    if path == "/api/assistant/rp-export":
                        vid_rp = (qs.get("vault_id") or [""])[0].strip()
                        src_rp = (qs.get("source") or [""])[0].strip()
                        fmt_rp = (qs.get("format") or ["html"])[0].strip().lower()
                        raw_pidx = (qs.get("page_idx") or ["0"])[0]
                        if fmt_rp not in {"html", "svg"}:
                            self._send_json(400, {"error": "导出格式仅支持 html 或 svg"})
                            return
                        try:
                            pidx_i = int(raw_pidx)
                        except ValueError:
                            pidx_i = 0
                        st_rp, info_rp = state._resolve_assistant_local_file(vault_id=vid_rp, source=src_rp)
                        if st_rp != 200:
                            self._send_json(st_rp, info_rp)
                            return
                        if info_rp.get("kind") != "axure":
                            self._send_json(400, {"error": "目标文档不是 Axure RP (.rp) 文件"})
                            return
                        fpath_rp = Path(info_rp["path"])
                        try:
                            if fmt_rp == "svg":
                                svg_text, pg_meta = render_rp_page_svg_by_index(fpath_rp, pidx_i)
                                dl_name = f"{pidx_i + 1:02d}-{_rp_safe_filename(str(pg_meta.get('title') or 'page'))}.svg"
                                disp = quote(dl_name, safe="")
                                self._send_bytes(
                                    200,
                                    svg_text.encode("utf-8"),
                                    "image/svg+xml; charset=utf-8",
                                    cache_control="no-store",
                                    extra_headers={
                                        "X-Content-Type-Options": "nosniff",
                                        "Content-Disposition": f"attachment; filename*=UTF-8''{disp}",
                                        "Content-Security-Policy": "default-src 'none'; img-src data:; style-src 'unsafe-inline'",
                                    },
                                )
                                return
                            ir_rp = extract_rp_visual_ir(fpath_rp, include_images=True)
                            html_text = render_rp_html(ir_rp)
                            dl_name = f"{_rp_safe_filename(fpath_rp.stem, 'prototype')}.html"
                            disp = quote(dl_name, safe="")
                            self._send_bytes(
                                200,
                                html_text.encode("utf-8"),
                                "text/html; charset=utf-8",
                                cache_control="no-store",
                                extra_headers={
                                    "X-Content-Type-Options": "nosniff",
                                    "Content-Disposition": f"attachment; filename*=UTF-8''{disp}",
                                    "Content-Security-Policy": "default-src 'none'; img-src data: blob:; script-src 'unsafe-inline'; style-src 'unsafe-inline'",
                                },
                            )
                            return
                        except IndexError as exc:
                            self._send_json(404, {"error": str(exc)})
                            return
                        except Exception as exc:
                            self._send_json(500, {"error": f"RP 导出失败：{exc}"})
                            return
                    if path == "/api/assistant/workspace":
                        req_conv = (qs.get("conv_id") or [""])[0]
                        req_eph = (qs.get("ephemeral_ws_id") or [""])[0]
                        req_ws = (qs.get("ws_id") or [""])[0]
                        try:
                            ws_id, _is_eph = state._resolve_workspace_id(
                                conv_id=req_conv,
                                ephemeral_ws_id=req_eph,
                                ws_id=req_ws,
                                create_if_missing=not bool(req_eph),
                            )
                        except KeyError as exc:
                            self._send_json(404, {"error": str(exc)})
                            return
                        self._send_json(200, state._build_workspace_payload(ws_id))
                        return
                    if path == "/api/assistant/workspace-preview":
                        req_ws = (qs.get("ws_id") or qs.get("ephemeral_ws_id") or qs.get("conv_id") or [""])[0]
                        req_aid = (qs.get("aid") or qs.get("artifact_id") or [""])[0]
                        req_rev = (qs.get("rev") or ["0"])[0]
                        req_file = (qs.get("file") or [""])[0].strip()
                        req_page = (qs.get("page") or [""])[0].strip()
                        try:
                            clean_ws = _validate_ws_id(req_ws)
                            clean_aid = _validate_aid(req_aid)
                            rev_i = int(req_rev)
                            if rev_i < 0:
                                raise ValueError("rev must be non-negative")
                        except ValueError as exc:
                            self._send_json(400, {"error": str(exc)})
                            return
                        if req_file and (
                            "/" in req_file
                            or "\\" in req_file
                            or ".." in req_file
                            or "\x00" in req_file
                            or not re.match(r"^[A-Za-z0-9._-]+\.png$", req_file)
                        ):
                            self._send_json(403, {"error": "非法预览文件名（路径穿越已拦截）"})
                            return
                        ws_dir = state.workspaces.get_workspace_dir(clean_ws)
                        if not ws_dir.is_dir():
                            self._send_json(404, {"error": f"工作区 '{clean_ws}' 不存在"})
                            return
                        pdir = (ws_dir / "previews" / clean_aid / f"rev_{rev_i}").resolve()
                        if not pdir.is_relative_to(ws_dir.resolve()) or not pdir.is_dir():
                            self._send_json(404, {"error": "未找到预览图目录"})
                            return
                        target_png: Path | None = None
                        if req_file:
                            cand = pdir / req_file
                            if cand.is_symlink() or not cand.resolve().is_relative_to(pdir) or not cand.is_file():
                                self._send_json(404, {"error": f"预览图 '{req_file}' 不存在"})
                                return
                            target_png = cand.resolve()
                        else:
                            pages = sorted(p for p in pdir.glob("page-*.png") if p.is_file() and not p.is_symlink())
                            if req_page:
                                try:
                                    page_i = int(req_page)
                                except ValueError:
                                    self._send_json(400, {"error": "非法的 page 参数"})
                                    return
                                if page_i < 1 or page_i > len(pages):
                                    self._send_json(404, {"error": f"预览页 {page_i} 不存在"})
                                    return
                                target_png = pages[page_i - 1].resolve()
                            elif pages:
                                target_png = pages[0].resolve()
                        if target_png is None or not target_png.is_relative_to(pdir) or not target_png.is_file():
                            self._send_json(404, {"error": "未找到预览图"})
                            return
                        self._send_bytes(
                            200,
                            target_png.read_bytes(),
                            "image/png",
                            cache_control="private, max-age=300",
                            extra_headers={"X-Content-Type-Options": "nosniff"},
                        )
                        return
                    if path == "/api/integrations/ima/status":
                        self._send_json(200, state.get_ima_status())
                        return
                    if path == "/api/integrations/ima/kbs":
                        self._send_json(200, state.list_ima_kbs())
                        return
                    if path == "/api/integrations/nas/status":
                        self._send_json(200, state.get_nas_status())
                        return
                    if path == "/api/integrations/svn/status":
                        self._send_json(200, state.get_svn_status())
                        return
                    if path == "/api/integrations/feishu/status":
                        redir = f"{self._gateway_base_url()}/api/integrations/feishu/oauth/callback"
                        self._send_json(200, state.get_feishu_status(redirect_uri=redir))
                        return
                    if path == "/api/integrations/feishu/qr/status":
                        sid_fs = (qs.get("session_id") or [""])[0].strip()
                        try:
                            self._send_json(200, state.get_feishu_qr_login_status(sid_fs))
                        except KeyError as exc:
                            self._send_json(404, {"error": str(exc)})
                        return
                    if path == "/api/integrations/dingtalk/status":
                        self._send_json(200, state.get_dingtalk_status(is_remote_client=self._is_remote_http_client()))
                        return
                    if path == "/api/integrations/dingtalk/login/status":
                        sid_dt = (qs.get("session_id") or [""])[0].strip()
                        try:
                            self._send_json(200, state.get_dingtalk_login_status(sid_dt))
                        except KeyError as exc:
                            self._send_json(404, {"error": str(exc)})
                        return
                    if path == "/api/integrations/dingtalk/wikis":
                        scope_dt = (qs.get("scope") or ["all"])[0].strip()
                        try:
                            self._send_json(200, state.list_dingtalk_wikis(scope=scope_dt))
                        except DwsError as exc:
                            code = 401 if exc.category == "auth" else 502
                            self._send_json(code, {"error": str(exc)})
                        return
                    if path == "/api/integrations/dingtalk/groups":
                        try:
                            self._send_json(200, state.list_dingtalk_groups())
                        except DwsError as exc:
                            code = 401 if exc.category == "auth" else 502
                            self._send_json(code, {"error": str(exc)})
                        return
                    if path == "/api/integrations/dingtalk/minutes/preview":
                        sc_m = (qs.get("scope") or ["all"])[0].strip()
                        days_raw = (qs.get("days") or ["30"])[0].strip()
                        days_m = int(days_raw) if days_raw.isdigit() else 30
                        tag_m = (qs.get("tag_id") or [""])[0].strip()
                        try:
                            self._send_json(200, state.preview_dingtalk_minutes(scope=sc_m, days=days_m, tag_id=tag_m))
                        except DwsError as exc:
                            code = 401 if exc.category == "auth" else 502
                            self._send_json(code, {"error": str(exc)})
                        return
                    if path == "/api/logs/list":
                        lim = int((qs.get("limit") or ["100"])[0])
                        before_raw = (qs.get("before_id") or [""])[0].strip()
                        before_id = int(before_raw) if before_raw.isdigit() else None
                        min_ms = float((qs.get("min_elapsed_ms") or ["0"])[0] or 0.0)
                        self._send_json(
                            200,
                            state.telemetry.list_invocations(
                                limit=lim,
                                before_id=before_id,
                                client=(qs.get("client") or [""])[0],
                                vault_id=(qs.get("vault_id") or [""])[0],
                                tool=(qs.get("tool") or [""])[0],
                                only_missing=(qs.get("only_missing") or ["0"])[0] in {"1", "true"},
                                only_errors=(qs.get("only_errors") or ["0"])[0] in {"1", "true"},
                                min_elapsed_ms=min_ms,
                                query=(qs.get("q") or [""])[0],
                            ),
                        )
                        return
                    if path == "/api/logs/stats":
                        hrs = int((qs.get("hours") or ["24"])[0])
                        self._send_json(200, state.telemetry.stats(hours=hrs))
                        return
                    if path == "/api/network/discover":
                        force = (qs.get("refresh") or ["0"])[0] in {"1", "true"}
                        self._send_json(200, state.discover_network(force_refresh=force))
                        return
                    if path == "/api/network/ip-access":
                        self._send_json(200, state.list_ip_access(current_client_ip=self._client_ip()))
                        return
                    if path == "/api/clients/scan":
                        clients = self._inspect_clients_enriched()
                        installed_clients = [c for c in clients if c.get("installed")]
                        synced_count = sum(1 for c in installed_clients if c.get("sync_status") == "synced")
                        self._send_json(
                            200,
                            {
                                "clients": clients,
                                "installed_count": len(installed_clients),
                                "synced_count": synced_count,
                                "total_supported": len(clients),
                            },
                        )
                        return
                    if path == "/api/memory/list":
                        vid = (qs.get("vault_id") or [""])[0]
                        st_f = (qs.get("status") or ["all"])[0]
                        kd_f = (qs.get("kind") or ["all"])[0]
                        sc_f = (qs.get("scope") or ["all"])[0]
                        q_f = (qs.get("q") or [""])[0]
                        sort_f = (qs.get("sort") or ["default"])[0]
                        as_of_f = (qs.get("as_of") or [""])[0]
                        tf_f = (qs.get("time_from") or [""])[0]
                        tt_f = (qs.get("time_to") or [""])[0]
                        self._send_json(
                            200,
                            state.list_memories(
                                vid,
                                status=st_f,
                                kind=kd_f,
                                scope=sc_f,
                                query=q_f,
                                sort=sort_f,
                                as_of=as_of_f,
                                time_from=tf_f,
                                time_to=tt_f,
                            ),
                        )
                        return
                    if path == "/api/memory/core":
                        self._send_json(200, state.get_global_memory_core())
                        return
                    if path == "/api/memory/portrait":
                        self._send_json(200, state.get_memory_portrait())
                        return
                    if path == "/api/memory/projects":
                        dd_raw = (qs.get("dormant_days") or ["90"])[0]
                        try:
                            dd = max(1, int(dd_raw))
                        except ValueError:
                            dd = 90
                        self._send_json(200, state.list_memory_projects(dormant_days=dd))
                        return
                    if path == "/api/memory/conflicts":
                        vid = (qs.get("vault_id") or ["__global__"])[0]
                        st_f = (qs.get("status") or ["open"])[0]
                        proj_f = (qs.get("project") or [""])[0]
                        self._send_json(200, state.list_memory_conflicts(vid, status=st_f, project=proj_f))
                        return
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    self.close_connection = True
                    return
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})
                    return

            if self._try_serve_static(path):
                return

            # SPA client-side route fallback when ui_dist is built
            if not path.startswith(("/api/", "/mcp", "/v1/", "/healthz")) and "." not in Path(path).name:
                if (ui_dist_dir / "index.html").is_file():
                    if not self._is_allowed_host():
                        self._send_json(403, {"error": "Disallowed Host header"})
                        return
                    if self._render_remote_gate_page():
                        return
                    self._serve_ui_index()
                    return

            self._send_json(404, {"error": f"Not found: {path}"})

        def do_DELETE(self) -> None:  # noqa: N802
            path = urlparse(self.path).path.rstrip("/") or "/"
            if self.try_gateway_delete(path):
                return
            self._send_json(404, {"error": f"Not found: {path}"})

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path.rstrip("/") or "/"
            if self.try_gateway_post(path):
                return

            if path == "/auth/logout":
                self._revoke_current_cookie()
                accept_hdr = (self.headers.get("Accept") or "").lower()
                ctype_hdr = (self.headers.get("Content-Type") or "").lower()
                if "application/json" in accept_hdr or "application/json" in ctype_hdr:
                    self._send_json(200, {"ok": True}, extra_headers={"Set-Cookie": self._clear_cookie_header()})
                else:
                    self._send_redirect("/", clear_cookie=True)
                return

            if path == "/auth/login":
                if not self._is_same_origin_allowed():
                    self._send_json(403, {"error": "Cross-origin login request blocked"})
                    return
                data, is_json, read_err = self._read_auth_payload()
                if read_err is not None:
                    if is_json:
                        self._send_json(400, {"error": read_err})
                    else:
                        self._send_html(
                            400,
                            _render_remote_login_html(
                                read_err,
                                show_default_hint=state.admin_auth.is_must_change_password(),
                                prefill_username=state.admin_auth.get_username(),
                            ),
                        )
                    return

                client_ip = self._client_ip()
                locked_s = login_limiter.check_locked(client_ip)
                if locked_s > 0:
                    msg = f"尝试次数过多，请 {locked_s} 秒后重试"
                    if is_json:
                        self._send_json(429, {"error": msg}, extra_headers={"Retry-After": str(locked_s)})
                    else:
                        self._send_html(
                            429,
                            _render_remote_login_html(
                                msg,
                                show_default_hint=state.admin_auth.is_must_change_password(),
                                prefill_username=data.get("username") or state.admin_auth.get_username(),
                            ),
                            extra_headers={"Retry-After": str(locked_s)},
                        )
                    return

                supplied_tok = (data.get("token") or "").strip()
                has_user_or_pwd = ("username" in data) or ("password" in data)
                supplied_user = data.get("username") or ""
                supplied_pwd = data.get("password") or ""

                # Branch B: legacy Bearer token login when token supplied without username/password
                if supplied_tok and not (supplied_user or supplied_pwd):
                    tok_hash = _verify_admin_token(supplied_tok)
                    if tok_hash is None:
                        lock_after = login_limiter.record_failure(client_ip)
                        status_code = 429 if lock_after > 0 else 401
                        msg = f"尝试次数过多，请 {lock_after} 秒后重试" if lock_after > 0 else "访问令牌无效或无管理权限"
                        hdrs = {"Retry-After": str(lock_after)} if lock_after > 0 else None
                        if is_json:
                            self._send_json(status_code, {"error": msg}, extra_headers=hdrs)
                        else:
                            self._send_html(
                                status_code,
                                _render_remote_login_html(
                                    msg,
                                    show_default_hint=state.admin_auth.is_must_change_password(),
                                    prefill_username=state.admin_auth.get_username(),
                                ),
                                extra_headers=hdrs,
                            )
                        return
                    login_limiter.record_success(client_ip)
                    sid = _mint_session(tok_hash)
                    if is_json:
                        self._send_json(
                            200,
                            {"ok": True},
                            extra_headers={"Set-Cookie": self._cookie_header(sid, _SESSION_TTL_SECONDS)},
                        )
                    else:
                        self._send_redirect("/", cookie_val=sid, max_age=_SESSION_TTL_SECONDS)
                    return

                # Branch A: username + password login
                ok_pw, must_change, canon_user = (
                    state.admin_auth.authenticate(supplied_user, supplied_pwd)
                    if has_user_or_pwd
                    else (False, False, state.admin_auth.get_username())
                )
                if not ok_pw:
                    lock_after = login_limiter.record_failure(client_ip)
                    status_code = 429 if lock_after > 0 else 401
                    msg = f"尝试次数过多，请 {lock_after} 秒后重试" if lock_after > 0 else "用户名或密码错误"
                    hdrs = {"Retry-After": str(lock_after)} if lock_after > 0 else None
                    if is_json:
                        self._send_json(status_code, {"error": msg}, extra_headers=hdrs)
                    else:
                        self._send_html(
                            status_code,
                            _render_remote_login_html(
                                msg,
                                show_default_hint=state.admin_auth.is_must_change_password(),
                                prefill_username=supplied_user or state.admin_auth.get_username(),
                            ),
                            extra_headers=hdrs,
                        )
                    return

                login_limiter.record_success(client_ip)
                cookie_val, ttl_sec = state.admin_auth.mint_session_cookie(
                    canon_user,
                    must_change_password=must_change,
                )
                if is_json:
                    self._send_json(
                        200,
                        {"ok": True, "must_change_password": must_change, "username": canon_user},
                        extra_headers={"Set-Cookie": self._cookie_header(cookie_val, ttl_sec)},
                    )
                else:
                    target = "/auth/change-password" if must_change else "/"
                    self._send_redirect(target, cookie_val=cookie_val, max_age=ttl_sec)
                return

            if path == "/auth/change-password":
                if not self._is_same_origin_allowed():
                    self._send_json(403, {"error": "Cross-origin password change blocked"})
                    return
                auth_st, meta = self._remote_auth_state()
                data, is_json, read_err = self._read_auth_payload()
                if auth_st not in {"must_change_password", "authenticated"} or not meta.get("jti"):
                    if is_json:
                        self._send_json(401, {"error": "Unauthorized: password login session required"})
                    else:
                        self._send_redirect("/")
                    return
                if read_err is not None:
                    if is_json:
                        self._send_json(400, {"error": read_err})
                    else:
                        f_csrf = state.admin_auth.mint_form_csrf(meta["jti"])
                        self._send_html(
                            400,
                            _render_force_password_change_html(
                                username=meta.get("username") or state.admin_auth.get_username(),
                                form_csrf=f_csrf,
                                error_msg=read_err,
                            ),
                        )
                    return
                supplied_csrf_hdr = (self.headers.get("X-WCTX-CSRF") or "").strip()
                hdr_csrf_ok = bool(supplied_csrf_hdr and hmac.compare_digest(supplied_csrf_hdr, csrf_token))
                form_csrf_ok = state.admin_auth.verify_form_csrf(meta["jti"], data.get("form_csrf") or "")
                if not (hdr_csrf_ok or form_csrf_ok):
                    if is_json:
                        self._send_json(403, {"error": "Missing or invalid CSRF token"})
                    else:
                        f_csrf = state.admin_auth.mint_form_csrf(meta["jti"])
                        self._send_html(
                            403,
                            _render_force_password_change_html(
                                username=meta.get("username") or state.admin_auth.get_username(),
                                form_csrf=f_csrf,
                                error_msg="表单校验失败，请刷新页面后重试",
                            ),
                        )
                    return

                cur_pwd = data.get("current_password") or ""
                new_pwd = data.get("new_password") or ""
                cfm_pwd = data.get("confirm_password")
                try:
                    res = state.admin_auth.change_password(cur_pwd, new_pwd, cfm_pwd)
                except PermissionError as exc:
                    if is_json:
                        self._send_json(401, {"error": str(exc)})
                    else:
                        f_csrf = state.admin_auth.mint_form_csrf(meta["jti"])
                        self._send_html(
                            401,
                            _render_force_password_change_html(
                                username=meta.get("username") or state.admin_auth.get_username(),
                                form_csrf=f_csrf,
                                error_msg=str(exc),
                            ),
                        )
                    return
                except ValueError as exc:
                    if is_json:
                        self._send_json(400, {"error": str(exc)})
                    else:
                        f_csrf = state.admin_auth.mint_form_csrf(meta["jti"])
                        self._send_html(
                            400,
                            _render_force_password_change_html(
                                username=meta.get("username") or state.admin_auth.get_username(),
                                form_csrf=f_csrf,
                                error_msg=str(exc),
                            ),
                        )
                    return

                state.admin_auth.revoke_jti(meta["jti"])
                new_cookie, ttl_sec = state.admin_auth.mint_session_cookie(
                    res["username"],
                    must_change_password=False,
                )
                if is_json:
                    self._send_json(
                        200,
                        {"ok": True, "username": res["username"]},
                        extra_headers={"Set-Cookie": self._cookie_header(new_cookie, ttl_sec)},
                    )
                else:
                    self._send_redirect("/", cookie_val=new_cookie, max_age=ttl_sec)
                return

            if not path.startswith("/api/"):
                self._send_json(404, {"error": f"Not found: {path}"})
                return

            if self._deny_remote_api():
                return

            if not self._require_admin_csrf():
                return
            if path.startswith("/api/assistant/") and not self._check_assistant_guard():
                return

            max_body_bytes = (
                MAX_EXPORT_REPORT_BYTES
                if path in {"/api/assistant/export-report", "/api/assistant/export-artifact"}
                else 4 * 1024 * 1024
            )
            body, err = self._read_json_body(max_bytes=max_body_bytes)
            if err is not None or not isinstance(body, dict):
                status_code = (
                    413
                    if (
                        path in {"/api/assistant/export-report", "/api/assistant/export-artifact"}
                        and err
                        and err.startswith("Payload exceeds ")
                    )
                    else 400
                )
                self._send_json(status_code, {"error": err or "JSON object body required"})
                return

            try:
                if path == "/api/auth/change-password":
                    _, auth_meta = self._remote_auth_state()
                    cur_pwd = str(body.get("current_password") or "")
                    new_pwd = str(body.get("new_password") or "")
                    cfm_pwd = (
                        str(body.get("confirm_password"))
                        if "confirm_password" in body and body.get("confirm_password") is not None
                        else None
                    )
                    try:
                        res = state.admin_auth.change_password(cur_pwd, new_pwd, cfm_pwd)
                    except (PermissionError, ValueError) as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                    extra_hdrs: dict[str, str] | None = None
                    if auth_meta.get("method") == "password":
                        if auth_meta.get("jti"):
                            state.admin_auth.revoke_jti(auth_meta["jti"])
                        new_cookie, ttl_sec = state.admin_auth.mint_session_cookie(
                            res["username"],
                            must_change_password=False,
                        )
                        extra_hdrs = {"Set-Cookie": self._cookie_header(new_cookie, ttl_sec)}
                    self._send_json(
                        200,
                        {"ok": True, "username": res["username"]},
                        extra_headers=extra_hdrs,
                    )
                    return

                if path == "/api/update/install":
                    target_ver = str(body.get("version") or "").strip()
                    code, payload = eff_updater.start_install(target_version=target_ver)
                    self._send_json(code, payload)
                    return

                if path == "/api/fs/inspect":
                    info = inspect_folder(str(body.get("path") or ""))
                    existing_ids = {v["id"] for v in state.list_vaults_detailed()}
                    info["suggested_id"] = _slugify_vault_id(info["suggested_name"], existing_ids)
                    self._send_json(200, info)
                    return

                if path == "/api/fs/mkdir":
                    parent = Path(str(body.get("parent") or "")).expanduser().resolve()
                    name = str(body.get("name") or "").strip().strip("/")
                    if not name or "/" in name or ".." in name:
                        raise ValueError("请输入合法的新文件夹名称")
                    target = parent / name
                    target.mkdir(parents=True, exist_ok=True)
                    self._send_json(200, {"created": str(target)})
                    return

                if path == "/api/vaults/onboard":
                    auto_cmp = body.get("auto_compile") if "auto_compile" in body else None
                    res = state.onboard_and_register(
                        path=str(body.get("path") or ""),
                        vault_id=str(body.get("vault_id") or ""),
                        name=str(body.get("name") or ""),
                        layout=str(body.get("layout") or ""),
                        adopt_loose_files=bool(body.get("adopt_loose_files", True)),
                        auto_compile=auto_cmp if isinstance(auto_cmp, bool) else None,
                        storage_mode=str(body.get("storage_mode") or "auto"),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/vaults/import-folder":
                    res = state.import_folder(
                        vault_id=str(body.get("vault_id") or ""),
                        external_folder=str(body.get("external_folder") or ""),
                        target_subfolder=str(body.get("target_subfolder") or ""),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/vaults/mount-folder":
                    res = state.mount_folder(
                        vault_id=str(body.get("vault_id") or ""),
                        external_folder=str(body.get("external_folder") or ""),
                        mount_name=str(body.get("mount_name") or ""),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/vaults/unmount-folder":
                    res = state.unmount_folder(
                        vault_id=str(body.get("vault_id") or ""),
                        mount_name=str(body.get("mount_name") or ""),
                        purge_mirrors=bool(body.get("purge_mirrors", True)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/vaults/relink":
                    res = state.relink_vault_source(
                        vault_id=str(body.get("vault_id") or ""),
                        new_source_dir=str(body.get("new_source_dir") or ""),
                        mount_name=str(body.get("mount_name") or ""),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/vaults/sync":
                    vid = str(body.get("vault_id") or "")
                    force_flag = bool(body.get("force", False))
                    trig = str(body.get("trigger") or "manual")
                    changed_scope = str(body.get("changed_scope") or "all").strip().lower() or "all"
                    try:
                        if bool(body.get("async", False)):
                            job = state.start_sync_job(
                                vid,
                                force=force_flag,
                                trigger=trig,
                                changed_scope=changed_scope,
                            )
                            self._send_json(202, job)
                        else:
                            res = state.sync_registered_vault(vid, force=force_flag)
                            self._send_json(200, res)
                    except ConflictError as exc:
                        self._send_json(409, {"error": str(exc), "code": exc.code})
                    return

                if path == "/api/vaults/compile":
                    vid = str(body.get("vault_id") or "")
                    max_items = int(body["max_items"]) if body.get("max_items") is not None else None
                    try:
                        job = state.start_compile_job(vid, max_items=max_items, trigger="manual")
                        self._send_json(202, job)
                    except ConflictError as exc:
                        self._send_json(409, {"error": str(exc), "code": exc.code})
                    return

                if path.startswith("/api/jobs/") and path.endswith("/cancel"):
                    jid = path[len("/api/jobs/"):-len("/cancel")].strip("/")
                    self._send_json(200, state.cancel_job(jid))
                    return

                if path == "/api/llm/config":
                    res = state.save_llm_compiler_config(body)
                    self._send_json(200, res)
                    return

                if path == "/api/llm/test":
                    res = state.test_llm_compiler(body)
                    self._send_json(200, res)
                    return

                if path == "/api/vaults/watch":
                    res = state.set_vault_watch(
                        str(body.get("vault_id") or ""),
                        enabled=bool(body.get("enabled", True)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/vaults/synonyms":
                    res = state.save_vault_synonyms(
                        str(body.get("vault_id") or ""),
                        body.get("groups") or [],
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/vaults/domain-profile":
                    res = state.save_vault_domain_profile(
                        str(body.get("vault_id") or ""),
                        body,
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/playground/inspect":
                    res = state.inspect_playground(
                        vault_id=str(body.get("vault_id") or ""),
                        question=str(body.get("question") or ""),
                        mode=str(body.get("mode") or "wiki_context"),
                        principal_spec=body.get("principal_spec"),
                        expanded_terms=body.get("expanded_terms"),
                        max_tokens=body.get("max_tokens"),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/assistant/config":
                    try:
                        res = state.set_assistant_vault_enabled(
                            str(body.get("vault_id") or ""),
                            bool(body.get("enabled")),
                        )
                        self._send_json(200, res)
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                    return

                if path == "/api/assistant/remote-confirm":
                    try:
                        res = state.set_remote_undeclared_confirm(
                            str(body.get("vault_id") or ""),
                            bool(body.get("confirmed", True)),
                            also_enable=bool(body.get("also_enable", False)),
                        )
                        self._send_json(200, res)
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                    return

                if path == "/api/assistant/remote-description":
                    res = state.set_remote_manual_description(
                        str(body.get("vault_id") or ""),
                        str(body.get("manual_description") or ""),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/assistant/llm":
                    res = state.update_assistant_llm_config(body)
                    self._send_json(200, res)
                    return

                if path == "/api/assistant/reset-tool-cache":
                    state._tool_support_cache.clear()
                    self._send_json(200, {"cleared": True})
                    return

                if path == "/api/assistant/history/rename":
                    cid = str(body.get("conv_id") or "").strip()
                    title = str(body.get("title") or "").strip()
                    updated_conv = state.conversations.rename_conversation(cid, title)
                    if updated_conv is None:
                        self._send_json(404, {"error": f"未找到对话 '{cid}'"})
                        return
                    self._send_json(200, {"conversation": updated_conv})
                    return

                if path == "/api/assistant/history/delete":
                    cid = str(body.get("conv_id") or "").strip()
                    deleted = state.conversations.delete(cid)
                    self._send_json(200, {"deleted": deleted, "conv_id": cid})
                    return

                if path == "/api/assistant/citation-read":
                    st_c, res_c = state.citation_read(
                        vault_id=str(body.get("vault_id") or ""),
                        source=str(body.get("source") or ""),
                        start_line=body.get("start_line"),
                        end_line=body.get("end_line"),
                        page_num=body.get("page_num"),
                        mode=str(body.get("mode") or "lines"),
                        full_document=bool(body.get("full_document", False)),
                        heading=str(body.get("heading") or ""),
                    )
                    self._send_json(st_c, res_c)
                    return

                if path == "/api/assistant/open-source-file":
                    client_ip = normalize_client_ip(self._client_ip())
                    if not is_loopback_ip(client_ip):
                        self._send_json(403, {"error": "仅允许本机回环地址调用系统默认程序打开原文件"})
                        return
                    st_o, res_o = state.open_assistant_source_file(
                        vault_id=str(body.get("vault_id") or ""),
                        source=str(body.get("source") or ""),
                    )
                    self._send_json(st_o, res_o)
                    return

                if path == "/api/assistant/save-note":
                    raw_cits = body.get("citations")
                    res_s = state.save_assistant_note(
                        vault_id=str(body.get("vault_id") or ""),
                        mode=str(body.get("mode") or "wiki_note"),
                        title=str(body.get("title") or ""),
                        question=str(body.get("question") or ""),
                        answer=str(body.get("answer") or ""),
                        citations=raw_cits if isinstance(raw_cits, list) else None,
                        memory_kind=str(body.get("memory_kind") or "insight"),
                    )
                    self._send_json(200, res_s)
                    return

                if path == "/api/assistant/export-report":
                    fmt = str(body.get("format") or "md").strip().lower()
                    r_title = str(body.get("title") or "").strip() or "深度研究报告"
                    r_q = str(body.get("question") or "").strip()
                    r_md = str(body.get("markdown") or "").strip()
                    raw_cits = body.get("citations")
                    cits_list = raw_cits if isinstance(raw_cits, list) else []
                    if not r_md:
                        self._send_json(400, {"error": "报告内容为空，无法导出"})
                        return
                    safe_name = re.sub(r"[\\/:*?\"<>|\s]+", "-", r_title).strip(".-_")[:60] or "research-report"
                    from urllib.parse import quote as _url_quote
                    ext = "docx" if fmt == "docx" else "md"
                    if ext == "docx":
                        raw_bytes = build_docx_report(title=r_title, question=r_q, markdown=r_md, citations=cits_list)
                        ctype = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                    else:
                        raw_bytes = build_markdown_report(title=r_title, question=r_q, markdown=r_md, citations=cits_list).encode("utf-8")
                        ctype = "text/markdown; charset=utf-8"
                    if len(raw_bytes) > MAX_EXPORT_REPORT_BYTES:
                        self._send_json(
                            413,
                            {"error": f"导出报告体积超过 {MAX_EXPORT_REPORT_BYTES // (1024 * 1024)} MiB 上限"},
                        )
                        return
                    fname = f"{safe_name}.{ext}"
                    self._send_bytes(
                        200,
                        raw_bytes,
                        ctype,
                        cache_control="no-store",
                        extra_headers={
                            "Content-Disposition": f"attachment; filename=\"report.{ext}\"; filename*=UTF-8''{_url_quote(fname)}",
                            "X-Content-Type-Options": "nosniff",
                        },
                    )
                    return

                if path == "/api/assistant/workspace/save":
                    try:
                        ws_id, _ = state._resolve_workspace_id(
                            conv_id=str(body.get("conv_id") or ""),
                            ephemeral_ws_id=str(body.get("ephemeral_ws_id") or ""),
                            ws_id=str(body.get("ws_id") or ""),
                            create_if_missing=not bool(body.get("ephemeral_ws_id")),
                        )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                        return
                    if body.get("base_rev") is None:
                        self._send_json(400, {"error": "缺少 base_rev 参数"})
                        return
                    try:
                        base_rev = int(body["base_rev"])
                    except (TypeError, ValueError):
                        self._send_json(400, {"error": "base_rev 必须为整数"})
                        return
                    cur_ir = state.workspaces.read_ir(ws_id)
                    if isinstance(body.get("blocks"), list):
                        next_blocks = list(body["blocks"])
                    elif "content" in body or "markdown" in body:
                        raw_md = str(body.get("content") if "content" in body else body.get("markdown") or "")
                        next_blocks = _markdown_to_doc_ir_blocks(raw_md)
                    else:
                        next_blocks = list(cur_ir.get("blocks") or [])
                    next_title = str(body["title"]) if "title" in body and body["title"] is not None else None
                    next_meta = dict(cur_ir.get("metadata") or {})
                    if body.get("doc_type"):
                        next_meta["doc_type"] = str(body["doc_type"]).strip()
                    try:
                        state.workspaces.write_ir(
                            ws_id,
                            base_rev=base_rev,
                            blocks=next_blocks,
                            title=next_title,
                            metadata=next_meta,
                        )
                    except WorkspaceConflictError as exc:
                        self._send_json(
                            409,
                            {"status": "conflict", "error": str(exc), "latest_rev": exc.latest_rev, "rev": exc.latest_rev},
                        )
                        return
                    self._send_json(200, state._build_workspace_payload(ws_id))
                    return

                if path == "/api/assistant/workspace/diff-action":
                    try:
                        ws_id, _ = state._resolve_workspace_id(
                            conv_id=str(body.get("conv_id") or ""),
                            ephemeral_ws_id=str(body.get("ephemeral_ws_id") or ""),
                            ws_id=str(body.get("ws_id") or ""),
                            create_if_missing=False,
                        )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                        return
                    hunk_id = str(body.get("hunk_id") or "").strip()
                    action = str(body.get("action") or "").strip().lower()
                    if not hunk_id or action not in {"accept", "reject"}:
                        self._send_json(400, {"error": "diff-action 需要有效的 hunk_id 与 action (accept|reject)"})
                        return
                    if body.get("base_rev") is None:
                        self._send_json(400, {"error": "缺少 base_rev 参数"})
                        return
                    try:
                        base_rev = int(body["base_rev"])
                    except (TypeError, ValueError):
                        self._send_json(400, {"error": "base_rev 必须为整数"})
                        return
                    try:
                        if action == "accept":
                            state.workspaces.accept_hunk(ws_id, hunk_id, base_rev=base_rev)
                        else:
                            state.workspaces.reject_hunk(ws_id, hunk_id, base_rev=base_rev)
                    except WorkspaceConflictError as exc:
                        self._send_json(
                            409,
                            {"status": "conflict", "error": str(exc), "latest_rev": exc.latest_rev, "rev": exc.latest_rev},
                        )
                        return
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                        return
                    self._send_json(200, state._build_workspace_payload(ws_id))
                    return

                if path == "/api/assistant/workspace/rollback":
                    try:
                        ws_id, _ = state._resolve_workspace_id(
                            conv_id=str(body.get("conv_id") or ""),
                            ephemeral_ws_id=str(body.get("ephemeral_ws_id") or ""),
                            ws_id=str(body.get("ws_id") or ""),
                            create_if_missing=False,
                        )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                        return
                    if body.get("target_rev") is None:
                        self._send_json(400, {"error": "缺少 target_rev 参数"})
                        return
                    try:
                        target_rev = int(body["target_rev"])
                        base_rev = int(body["base_rev"]) if body.get("base_rev") is not None else None
                    except (TypeError, ValueError):
                        self._send_json(400, {"error": "target_rev/base_rev 必须为整数"})
                        return
                    try:
                        state.workspaces.rollback(ws_id, target_rev=target_rev, base_rev=base_rev)
                    except WorkspaceConflictError as exc:
                        self._send_json(
                            409,
                            {"status": "conflict", "error": str(exc), "latest_rev": exc.latest_rev, "rev": exc.latest_rev},
                        )
                        return
                    except FileNotFoundError as exc:
                        self._send_json(404, {"error": str(exc)})
                        return
                    self._send_json(200, state._build_workspace_payload(ws_id))
                    return

                if path == "/api/assistant/workspace/import-turn":
                    try:
                        ws_id, _ = state._resolve_workspace_id(
                            conv_id=str(body.get("conv_id") or ""),
                            ephemeral_ws_id=str(body.get("ephemeral_ws_id") or ""),
                            ws_id=str(body.get("ws_id") or ""),
                            create_if_missing=True,
                        )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                        return
                    cur_ir = state.workspaces.read_ir(ws_id)
                    eff_base = (
                        int(body["base_rev"])
                        if body.get("base_rev") is not None
                        else int(cur_ir.get("rev") or 0)
                    )
                    raw_text = str(
                        body.get("answer") or body.get("markdown") or body.get("content") or ""
                    ).strip()
                    if not raw_text:
                        self._send_json(400, {"error": "导入内容为空"})
                        return
                    title = str(
                        body.get("title") or body.get("question") or cur_ir.get("title") or "工作台文稿"
                    ).strip()[:120]
                    blocks = _markdown_to_doc_ir_blocks(raw_text)
                    try:
                        state.workspaces.write_ir(
                            ws_id,
                            base_rev=eff_base,
                            blocks=blocks,
                            title=title,
                            pending_hunks=[],
                        )
                    except WorkspaceConflictError as exc:
                        self._send_json(
                            409,
                            {"status": "conflict", "error": str(exc), "latest_rev": exc.latest_rev, "rev": exc.latest_rev},
                        )
                        return
                    raw_cits = body.get("citations")
                    if isinstance(raw_cits, list) and raw_cits:
                        cur_pool = state.workspaces.load_evidence_pool(ws_id, pool_cls=EvidencePool)
                        incoming_pool = EvidencePool.from_snapshot({"items": [c for c in raw_cits if isinstance(c, dict)]})
                        if not cur_pool._items:
                            cur_pool = incoming_pool
                        else:
                            existing_ns = {int(c["n"]) for c in cur_pool._items if c.get("n") is not None}
                            for item in incoming_pool._items:
                                if int(item["n"]) not in existing_ns:
                                    cur_pool._items.append(item)
                                    existing_ns.add(int(item["n"]))
                            cur_pool._next_n = max(
                                cur_pool._next_n,
                                max(existing_ns, default=0) + 1,
                            )
                        state.workspaces.save_evidence_pool(ws_id, cur_pool)
                    self._send_json(200, state._build_workspace_payload(ws_id))
                    return

                if path == "/api/assistant/workspace/save-wiki":
                    vid = str(body.get("vault_id") or "").strip()
                    if not vid:
                        self._send_json(400, {"error": "请选择目标本地知识库"})
                        return
                    try:
                        rec = state.get_vault_record(vid)
                    except KeyError:
                        self._send_json(404, {"error": f"未找到知识库 '{vid}'"})
                        return
                    if rec.get("kind") == "remote":
                        self._send_json(403, {"error": "远端只读库禁止写入，请选择本地知识库"})
                        return
                    if rec.get("source_type") in READONLY_SYNC_SOURCE_TYPES:
                        self._send_json(403, {"error": "只读同步库禁止写入，请选择本地知识库"})
                        return
                    try:
                        ws_id, _ = state._resolve_workspace_id(
                            conv_id=str(body.get("conv_id") or ""),
                            ephemeral_ws_id=str(body.get("ephemeral_ws_id") or ""),
                            ws_id=str(body.get("ws_id") or ""),
                            create_if_missing=False,
                        )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                        return
                    vpath = state.get_vault_path(vid)
                    vcfg = VaultConfig.load(vpath)
                    wiki_root_res = vcfg.wiki_root.resolve()
                    src_root_res = vcfg.sources_root.resolve()
                    if wiki_root_res == src_root_res or wiki_root_res.is_relative_to(src_root_res):
                        self._send_json(403, {"error": "禁止写入只读原资料目录 (sources_root)"})
                        return
                    vcfg.wiki_root.mkdir(parents=True, exist_ok=True)

                    aid = str(body.get("artifact_id") or body.get("aid") or "").strip() or None
                    aext = str(body.get("artifact_ext") or "").strip() or None
                    raw_content = body.get("content")
                    if aid is None and raw_content is None:
                        cur_ir = state.workspaces.read_ir(ws_id)
                        raw_content = state._blocks_to_markdown(
                            str(cur_ir.get("title") or ""),
                            list(cur_ir.get("blocks") or []),
                        ) + "\n"
                    rel_path = str(body.get("relative_path") or "").strip()
                    if not rel_path:
                        raw_name = str(body.get("filename") or body.get("title") or "studio-note").strip()
                        slug = re.sub(r"[\\/:*?\"<>|\s]+", "-", raw_name).strip(".-_")[:60] or f"studio-note-{secrets.token_hex(3)}"
                        if aid:
                            art_p = state.workspaces.get_artifact_path(ws_id, aid, ext=aext)
                            ext_suf = art_p.suffix if art_p is not None else ".md"
                            rel_path = slug if slug.endswith(ext_suf) else f"{slug}{ext_suf}"
                        else:
                            rel_path = slug if slug.endswith(".md") else f"{slug}.md"
                    try:
                        target = state.workspaces.save_to_wiki_root(
                            ws_id,
                            wiki_root=vcfg.wiki_root,
                            relative_path=rel_path,
                            content=raw_content,
                            artifact_id=aid,
                            artifact_ext=aext,
                            overwrite=bool(body.get("overwrite", False)),
                        )
                    except WorkspaceSecurityError as exc:
                        self._send_json(403, {"error": str(exc)})
                        return
                    except FileExistsError as exc:
                        self._send_json(409, {"error": str(exc)})
                        return
                    except FileNotFoundError as exc:
                        self._send_json(404, {"error": str(exc)})
                        return

                    rel_in_vault = target.relative_to(vpath).as_posix()
                    if target.suffix.lower() == ".md":
                        try:
                            snapshot_wiki_hashes(vpath, page=rel_in_vault)
                        except Exception:
                            pass
                        rebuild_index(vpath)
                        state.gateway.upsert_vault(vid, vpath)
                        state._compile_plan_cache.pop(vid, None)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "status": "ok",
                            "vault_id": vid,
                            "path": rel_in_vault,
                            "filename": target.name,
                        },
                    )
                    return

                if path == "/api/assistant/workspace/close-ephemeral":
                    eph_id = str(body.get("ephemeral_ws_id") or body.get("ws_id") or "").strip()
                    if not eph_id:
                        self._send_json(400, {"error": "缺少 ephemeral_ws_id"})
                        return
                    closed = state.workspaces.close_ephemeral(eph_id)
                    self._send_json(200, {"ok": True, "closed": bool(closed), "ephemeral_ws_id": eph_id})
                    return

                if path == "/api/assistant/office-preview":
                    max_rows = max(1, min(200, int(body.get("max_rows") or 50)))
                    dpi = max(72, min(240, int(body.get("dpi") or 150)))
                    max_pages = max(1, min(50, int(body.get("max_pages") or 20)))
                    aid = str(body.get("artifact_id") or body.get("aid") or "").strip()
                    vid = str(body.get("vault_id") or "").strip()
                    src = str(body.get("source") or "").strip()
                    if aid:
                        try:
                            ws_id, _ = state._resolve_workspace_id(
                                conv_id=str(body.get("conv_id") or ""),
                                ephemeral_ws_id=str(body.get("ephemeral_ws_id") or ""),
                                ws_id=str(body.get("ws_id") or ""),
                                create_if_missing=False,
                            )
                        except KeyError as exc:
                            self._send_json(404, {"error": str(exc)})
                            return
                        art_path = state.workspaces.get_artifact_path(ws_id, aid)
                        if art_path is None:
                            self._send_json(404, {"error": f"工作区未找到产物 '{aid}'"})
                            return
                        art_rev = 0
                        meta_p = art_path.parent / f"{aid}.meta.json"
                        if meta_p.is_file():
                            try:
                                art_rev = int((json.loads(meta_p.read_text(encoding="utf-8")) or {}).get("rev") or 0)
                            except (OSError, ValueError):
                                art_rev = 0
                        ws_dir = state.workspaces.get_workspace_dir(ws_id)
                        res_p = render_office_preview(
                            art_path,
                            output_dir=ws_dir / "previews",
                            aid=aid,
                            rev=art_rev,
                            max_pages=max_pages,
                            dpi=dpi,
                            include_inspect=True,
                        )
                        preview_urls = [
                            f"/api/assistant/workspace-preview?ws_id={quote(ws_id)}&aid={quote(aid)}&rev={art_rev}&file={quote(Path(p).name)}"
                            for p in (res_p.get("pages") or [])
                        ]
                        self._send_json(
                            200,
                            {
                                "status": "ok",
                                "kind": art_path.suffix.lstrip(".").lower(),
                                "inspect": res_p.get("inspect"),
                                "preview_urls": preview_urls,
                                "fallback_reason": str(res_p.get("reason") or ""),
                                "message": str(res_p.get("message") or ""),
                                "degraded": bool(res_p.get("degraded")),
                                "page_count": len(preview_urls),
                                "aid": aid,
                                "rev": art_rev,
                            },
                        )
                        return

                    if vid and src:
                        st_c, info = state._resolve_assistant_local_file(vault_id=vid, source=src)
                        if st_c != 200:
                            self._send_json(st_c, info)
                            return
                        if info.get("kind") != "office":
                            self._send_json(400, {"error": "目标文档不是 Office 文件 (.docx/.xlsx/.pptx)"})
                            return
                        fpath = Path(info["path"])
                        ext = fpath.suffix.lstrip(".").lower()
                        if is_private_vault(info["cfg"], vault_id=vid, config_dir=state.config_dir):
                            inspect_data = inspect_office_file(fpath, max_rows=max_rows)
                            self._send_json(
                                200,
                                {
                                    "status": "ok",
                                    "kind": ext,
                                    "inspect": inspect_data,
                                    "preview_urls": [],
                                    "fallback_reason": "sensitive_vault_inspect_only",
                                    "message": "敏感知识库仅执行内存级结构化预览",
                                    "degraded": True,
                                    "page_count": 0,
                                },
                            )
                            return
                        preview_ws = "src-preview"
                        state.workspaces.open_workspace(preview_ws)
                        norm_src_key = str(info.get("norm_source") or src)
                        src_aid = f"src_{hashlib.sha256(f'{vid}:{norm_src_key}'.encode('utf-8')).hexdigest()[:12]}"
                        try:
                            src_rev = int(fpath.stat().st_mtime_ns // 1_000_000)
                        except OSError:
                            src_rev = 0
                        ws_dir = state.workspaces.get_workspace_dir(preview_ws)
                        res_p = render_office_preview(
                            fpath,
                            output_dir=ws_dir / "previews",
                            aid=src_aid,
                            rev=src_rev,
                            max_pages=max_pages,
                            dpi=dpi,
                            include_inspect=True,
                        )
                        preview_urls = [
                            f"/api/assistant/workspace-preview?ws_id={quote(preview_ws)}&aid={quote(src_aid)}&rev={src_rev}&file={quote(Path(p).name)}"
                            for p in (res_p.get("pages") or [])
                        ]
                        self._send_json(
                            200,
                            {
                                "status": "ok",
                                "kind": ext,
                                "inspect": res_p.get("inspect"),
                                "preview_urls": preview_urls,
                                "fallback_reason": str(res_p.get("reason") or ""),
                                "message": str(res_p.get("message") or ""),
                                "degraded": bool(res_p.get("degraded")),
                                "page_count": len(preview_urls),
                                "aid": src_aid,
                                "rev": src_rev,
                            },
                        )
                        return

                    self._send_json(400, {"error": "office-preview 需要 artifact_id 或 vault_id + source"})
                    return

                if path == "/api/assistant/rp-preview":
                    vid = str(body.get("vault_id") or "").strip()
                    src = str(body.get("source") or "").strip()
                    if not vid or not src:
                        self._send_json(400, {"error": "rp-preview 需要 vault_id + source"})
                        return
                    st_rp, info_rp = state._resolve_assistant_local_file(vault_id=vid, source=src)
                    if st_rp != 200:
                        self._send_json(st_rp, info_rp)
                        return
                    if info_rp.get("kind") != "axure":
                        self._send_json(400, {"error": "目标文档不是 Axure RP (.rp) 文件"})
                        return
                    fpath_rp = Path(info_rp["path"])
                    try:
                        meta = inspect_rp_file(fpath_rp)
                    except Exception as exc:
                        self._send_json(500, {"error": f"RP 结构解析失败：{exc}"})
                        return
                    self._send_json(
                        200,
                        {
                            "status": "ok",
                            "kind": "axure",
                            **meta,
                        },
                    )
                    return

                if path == "/api/assistant/export-artifact":
                    from urllib.parse import quote as _url_quote

                    aid = str(body.get("artifact_id") or body.get("aid") or "").strip()
                    req_fmt = str(body.get("format") or "").strip().lower().lstrip(".")
                    r_title = str(body.get("title") or "").strip() or "工作台导出"
                    r_q = str(body.get("question") or "").strip()
                    raw_cits = body.get("citations")
                    cits_list = raw_cits if isinstance(raw_cits, list) else []

                    raw_bytes: bytes
                    ext: str
                    if aid:
                        try:
                            ws_id, _ = state._resolve_workspace_id(
                                conv_id=str(body.get("conv_id") or ""),
                                ephemeral_ws_id=str(body.get("ephemeral_ws_id") or ""),
                                ws_id=str(body.get("ws_id") or ""),
                                create_if_missing=False,
                            )
                        except KeyError as exc:
                            self._send_json(404, {"error": str(exc)})
                            return
                        art_path = state.workspaces.get_artifact_path(ws_id, aid, ext=req_fmt or None)
                        if art_path is None:
                            self._send_json(404, {"error": f"工作区未找到产物 '{aid}'"})
                            return
                        ext = art_path.suffix.lstrip(".").lower()
                        if ext not in {"md", "docx", "xlsx", "pptx"}:
                            self._send_json(400, {"error": f"不支持的导出格式 '{ext}'"})
                            return
                        raw_bytes = art_path.read_bytes()
                    else:
                        ext = req_fmt or "md"
                        if ext not in {"md", "docx", "xlsx", "pptx"}:
                            self._send_json(400, {"error": f"不支持的导出格式 '{ext}'，仅支持 md/docx/xlsx/pptx"})
                            return
                        r_md = str(body.get("markdown") or body.get("content") or "").strip()
                        r_blocks = body.get("blocks") if isinstance(body.get("blocks"), list) else None
                        if not r_md and not r_blocks and not body.get("sheets") and not body.get("slides"):
                            if body.get("conv_id") or body.get("ephemeral_ws_id") or body.get("ws_id"):
                                try:
                                    ws_id, _ = state._resolve_workspace_id(
                                        conv_id=str(body.get("conv_id") or ""),
                                        ephemeral_ws_id=str(body.get("ephemeral_ws_id") or ""),
                                        ws_id=str(body.get("ws_id") or ""),
                                        create_if_missing=False,
                                    )
                                    cur_ir = state.workspaces.read_ir(ws_id)
                                    if not body.get("title") and cur_ir.get("title"):
                                        r_title = str(cur_ir["title"])
                                    r_blocks = list(cur_ir.get("blocks") or [])
                                    r_md = state._blocks_to_markdown(r_title, r_blocks)
                                    if not cits_list:
                                        ep_pool = state.workspaces.load_evidence_pool(ws_id, pool_cls=EvidencePool)
                                        cits_list = ep_pool.snapshot()[0]
                                except KeyError:
                                    pass
                        if ext == "md":
                            if not r_md and r_blocks:
                                r_md = state._blocks_to_markdown(r_title, r_blocks)
                            if not r_md:
                                self._send_json(400, {"error": "导出内容为空"})
                                return
                            raw_bytes = build_markdown_report(
                                title=r_title,
                                question=r_q,
                                markdown=r_md,
                                citations=cits_list,
                            ).encode("utf-8")
                        elif ext == "docx":
                            if not r_md and not r_blocks:
                                self._send_json(400, {"error": "导出内容为空"})
                                return
                            raw_bytes = build_docx(
                                title=r_title,
                                question=r_q,
                                markdown=r_md,
                                blocks=r_blocks if not r_md else None,
                                citations=cits_list,
                                include_report_header=bool(body.get("include_report_header", True)),
                            )
                        elif ext == "xlsx":
                            sheets = body.get("sheets")
                            if not isinstance(sheets, list) or not sheets:
                                eff_md = r_md or (state._blocks_to_markdown(r_title, r_blocks) if r_blocks else "")
                                if not eff_md:
                                    self._send_json(400, {"error": "缺少 sheets 或可导出的表格内容"})
                                    return
                                sheets = state._markdown_tables_to_sheets(r_title, eff_md)
                            raw_bytes = build_xlsx(sheets=sheets)
                        else:  # pptx
                            slides = body.get("slides")
                            if not isinstance(slides, list) or not slides:
                                eff_md = r_md or (state._blocks_to_markdown(r_title, r_blocks) if r_blocks else "")
                                if not eff_md:
                                    self._send_json(400, {"error": "缺少 slides 或可导出的幻灯片内容"})
                                    return
                                slides = state._markdown_to_slides(r_title, eff_md)
                            raw_bytes = build_pptx(slides=slides, title=r_title)

                    if len(raw_bytes) > MAX_EXPORT_REPORT_BYTES:
                        self._send_json(
                            413,
                            {"error": f"导出产物体积超过 {MAX_EXPORT_REPORT_BYTES // (1024 * 1024)} MiB 上限"},
                        )
                        return
                    ctype_map = {
                        "md": "text/markdown; charset=utf-8",
                        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                    }
                    safe_name = re.sub(r"[\\/:*?\"<>|\s]+", "-", r_title).strip(".-_")[:60] or "artifact"
                    fname = f"{safe_name}.{ext}"
                    self._send_bytes(
                        200,
                        raw_bytes,
                        ctype_map[ext],
                        cache_control="no-store",
                        extra_headers={
                            "Content-Disposition": f"attachment; filename=\"artifact.{ext}\"; filename*=UTF-8''{_url_quote(fname)}",
                            "X-Content-Type-Options": "nosniff",
                        },
                    )
                    return

                if path == "/api/vaults/import-url":
                    raw_urls = body.get("urls")
                    if isinstance(raw_urls, str):
                        urls_list = [ln.strip() for ln in raw_urls.splitlines() if ln.strip()]
                    elif isinstance(raw_urls, list):
                        urls_list = [str(u).strip() for u in raw_urls if str(u).strip()]
                    else:
                        single_u = str(body.get("url") or "").strip()
                        urls_list = [single_u] if single_u else []
                    res_imp = state.import_vault_urls(
                        vault_id=str(body.get("vault_id") or ""),
                        urls=urls_list,
                        folder=str(body.get("folder") or ""),
                        overwrite=bool(body.get("overwrite", False)),
                    )
                    self._send_json(200, res_imp)
                    return

                if path == "/api/vaults/import-content":
                    res_imp = state.import_vault_content(
                        vault_id=str(body.get("vault_id") or ""),
                        content=str(body.get("content") or ""),
                        source_url=str(body.get("source_url") or ""),
                        title=str(body.get("title") or ""),
                        content_format=str(body.get("content_format") or "auto"),
                        folder=str(body.get("folder") or ""),
                        overwrite=bool(body.get("overwrite", False)),
                    )
                    self._send_json(200, res_imp)
                    return

                if path == "/api/integrations/ima/credentials":
                    if body.get("clear"):
                        self._send_json(200, state.clear_ima_credentials())
                        return
                    res_ima = state.save_ima_credentials(
                        client_id=str(body.get("client_id") or ""),
                        api_key=str(body.get("api_key") or ""),
                        verify=bool(body.get("verify", True)),
                    )
                    self._send_json(200, res_ima)
                    return

                if path == "/api/integrations/ima/connect":
                    res_conn = state.connect_ima_kb(
                        kb_id=str(body.get("kb_id") or ""),
                        kb_name=str(body.get("kb_name") or ""),
                        vault_id=str(body.get("vault_id") or ""),
                        sync_now=bool(body.get("sync_now", True)),
                        async_sync=bool(body.get("async", True)),
                    )
                    self._send_json(200, res_conn)
                    return

                if path == "/api/integrations/ima/sync":
                    vid_ima = str(body.get("vault_id") or "").strip()
                    if not vid_ima:
                        self._send_json(400, {"error": "缺少 vault_id"})
                        return
                    job_ima = state.start_sync_job(vid_ima, force=bool(body.get("force", False)), trigger="manual")
                    self._send_json(200, job_ima)
                    return

                if path == "/api/integrations/ima/disconnect":
                    res_disc = state.disconnect_ima_kb(
                        vault_id=str(body.get("vault_id") or ""),
                        clear_credentials=bool(body.get("clear_credentials", False)),
                    )
                    self._send_json(200, res_disc)
                    return

                if path == "/api/integrations/nas/connections":
                    try:
                        if body.get("delete_id"):
                            self._send_json(200, state.delete_nas_connection(str(body.get("delete_id") or "")))
                            return
                        res_nas = state.save_nas_connection(
                            connection_id=str(body.get("connection_id") or ""),
                            name=str(body.get("name") or ""),
                            base_url=str(body.get("base_url") or ""),
                            protocol=str(body.get("protocol") or "auto"),
                            username=str(body.get("username") or ""),
                            password=str(body.get("password") or ""),
                            insecure_tls=bool(body.get("insecure_tls", False)),
                            verify=bool(body.get("verify", True)),
                        )
                        self._send_json(200, res_nas)
                    except NasSyncError as exc:
                        code = {"auth": 401, "permission": 403, "not_found": 404, "protocol": 400}.get(exc.category, 502)
                        self._send_json(code, {"error": str(exc)})
                    return

                if path == "/api/integrations/nas/browse":
                    try:
                        res_nb = state.browse_nas(
                            connection_id=str(body.get("connection_id") or ""),
                            remote_path=str(body.get("remote_path") or "/"),
                        )
                        self._send_json(200, res_nb)
                    except NasSyncError as exc:
                        code = {"auth": 401, "permission": 403, "not_found": 404, "protocol": 400}.get(exc.category, 502)
                        self._send_json(code, {"error": str(exc)})
                    return

                if path == "/api/integrations/nas/connect":
                    try:
                        res_nc = state.connect_nas_folder(
                            connection_id=str(body.get("connection_id") or ""),
                            remote_path=str(body.get("remote_path") or "/"),
                            vault_name=str(body.get("vault_name") or ""),
                            vault_id=str(body.get("vault_id") or ""),
                            sync_now=bool(body.get("sync_now", True)),
                            async_sync=bool(body.get("async", True)),
                        )
                        self._send_json(200, res_nc)
                    except NasSyncError as exc:
                        code = {"auth": 401, "permission": 403, "not_found": 404, "protocol": 400}.get(exc.category, 502)
                        self._send_json(code, {"error": str(exc)})
                    return

                if path == "/api/integrations/nas/sync":
                    vid_nas = str(body.get("vault_id") or "").strip()
                    if not vid_nas:
                        self._send_json(400, {"error": "缺少 vault_id"})
                        return
                    self._send_json(200, state.start_sync_job(vid_nas, force=bool(body.get("force", False)), trigger="manual"))
                    return

                if path == "/api/integrations/nas/disconnect":
                    self._send_json(200, state.disconnect_nas_vault(vault_id=str(body.get("vault_id") or "")))
                    return

                if path == "/api/integrations/svn/connections":
                    try:
                        if body.get("delete_id"):
                            self._send_json(200, state.delete_svn_connection(str(body.get("delete_id") or "")))
                            return
                        res_svn = state.save_svn_connection(
                            connection_id=str(body.get("connection_id") or ""),
                            name=str(body.get("name") or ""),
                            repo_url=str(body.get("repo_url") or ""),
                            username=str(body.get("username") or ""),
                            password=str(body.get("password") or ""),
                            insecure_tls=bool(body.get("insecure_tls", False)),
                            verify=bool(body.get("verify", True)),
                        )
                        self._send_json(200, res_svn)
                    except SvnSyncError as exc:
                        code = {"auth": 401, "permission": 403, "not_found": 404, "protocol": 400}.get(exc.category, 502)
                        self._send_json(code, {"error": str(exc)})
                    return

                if path == "/api/integrations/svn/browse":
                    try:
                        res_sb = state.browse_svn(
                            connection_id=str(body.get("connection_id") or ""),
                            remote_path=str(body.get("remote_path") or ""),
                        )
                        self._send_json(200, res_sb)
                    except SvnSyncError as exc:
                        code = {"auth": 401, "permission": 403, "not_found": 404, "protocol": 400}.get(exc.category, 502)
                        self._send_json(code, {"error": str(exc)})
                    return

                if path == "/api/integrations/svn/connect":
                    try:
                        res_sc = state.connect_svn_path(
                            connection_id=str(body.get("connection_id") or ""),
                            remote_path=str(body.get("remote_path") or ""),
                            vault_name=str(body.get("vault_name") or ""),
                            vault_id=str(body.get("vault_id") or ""),
                            sync_now=bool(body.get("sync_now", True)),
                            async_sync=bool(body.get("async", True)),
                        )
                        self._send_json(200, res_sc)
                    except SvnSyncError as exc:
                        code = {"auth": 401, "permission": 403, "not_found": 404, "protocol": 400}.get(exc.category, 502)
                        self._send_json(code, {"error": str(exc)})
                    return

                if path == "/api/integrations/svn/sync":
                    vid_svn = str(body.get("vault_id") or "").strip()
                    if not vid_svn:
                        self._send_json(400, {"error": "缺少 vault_id"})
                        return
                    self._send_json(200, state.start_sync_job(vid_svn, force=bool(body.get("force", False)), trigger="manual"))
                    return

                if path == "/api/integrations/svn/disconnect":
                    self._send_json(200, state.disconnect_svn_vault(vault_id=str(body.get("vault_id") or "")))
                    return

                if path == "/api/integrations/feishu/connections":
                    try:
                        if body.get("delete_id"):
                            self._send_json(200, state.delete_feishu_connection(str(body.get("delete_id") or "")))
                            return
                        if body.get("clear_user_auth_id"):
                            self._send_json(200, state.clear_feishu_user_auth(str(body.get("clear_user_auth_id") or "")))
                            return
                        res_fs = state.save_feishu_connection(
                            connection_id=str(body.get("connection_id") or ""),
                            name=str(body.get("name") or ""),
                            domain=str(body.get("domain") or "feishu"),
                            app_id=str(body.get("app_id") or ""),
                            app_secret=str(body.get("app_secret") or ""),
                            verify=bool(body.get("verify", True)),
                        )
                        self._send_json(200, res_fs)
                    except FeishuSyncError as exc:
                        code = {"auth": 401, "permission": 403, "not_found": 404, "protocol": 400, "rate_limit": 429}.get(exc.category, 502)
                        self._send_json(code, {"error": str(exc)})
                    return

                if path == "/api/integrations/feishu/oauth/start":
                    try:
                        redir = str(body.get("redirect_uri") or "").strip() or f"{self._gateway_base_url()}/api/integrations/feishu/oauth/callback"
                        self._send_json(
                            200,
                            state.start_feishu_oauth(
                                connection_id=str(body.get("connection_id") or ""),
                                redirect_uri=redir,
                            ),
                        )
                    except FeishuSyncError as exc:
                        code = {"auth": 401, "permission": 403, "not_found": 404, "protocol": 400, "rate_limit": 429}.get(exc.category, 502)
                        self._send_json(code, {"error": str(exc)})
                    return

                if path == "/api/integrations/feishu/spaces":
                    try:
                        self._send_json(
                            200,
                            state.list_feishu_spaces(connection_id=str(body.get("connection_id") or "")),
                        )
                    except FeishuSyncError as exc:
                        code = {"auth": 401, "permission": 403, "not_found": 404, "protocol": 400, "rate_limit": 429}.get(exc.category, 502)
                        self._send_json(code, {"error": str(exc)})
                    return

                if path == "/api/integrations/feishu/browse":
                    try:
                        self._send_json(
                            200,
                            state.browse_feishu_nodes(
                                connection_id=str(body.get("connection_id") or ""),
                                space_id=str(body.get("space_id") or ""),
                                parent_node_token=str(body.get("parent_node_token") or ""),
                            ),
                        )
                    except FeishuSyncError as exc:
                        code = {"auth": 401, "permission": 403, "not_found": 404, "protocol": 400, "rate_limit": 429}.get(exc.category, 502)
                        self._send_json(code, {"error": str(exc)})
                    return

                if path == "/api/integrations/feishu/resolve":
                    try:
                        self._send_json(
                            200,
                            state.resolve_feishu_url(
                                connection_id=str(body.get("connection_id") or ""),
                                url_or_token=str(body.get("url_or_token") or ""),
                            ),
                        )
                    except FeishuSyncError as exc:
                        code = {"auth": 401, "permission": 403, "not_found": 404, "protocol": 400, "rate_limit": 429}.get(exc.category, 502)
                        self._send_json(code, {"error": str(exc)})
                    return

                if path == "/api/integrations/feishu/connect":
                    try:
                        self._send_json(
                            200,
                            state.connect_feishu_space(
                                connection_id=str(body.get("connection_id") or ""),
                                space_id=str(body.get("space_id") or ""),
                                node_token=str(body.get("node_token") or ""),
                                vault_name=str(body.get("vault_name") or ""),
                                vault_id=str(body.get("vault_id") or ""),
                                sync_now=bool(body.get("sync_now", True)),
                                async_sync=bool(body.get("async", True)),
                            ),
                        )
                    except FeishuSyncError as exc:
                        code = {"auth": 401, "permission": 403, "not_found": 404, "protocol": 400, "rate_limit": 429}.get(exc.category, 502)
                        self._send_json(code, {"error": str(exc)})
                    return

                if path == "/api/integrations/feishu/sync":
                    vid_fs = str(body.get("vault_id") or "").strip()
                    if not vid_fs:
                        self._send_json(400, {"error": "缺少 vault_id"})
                        return
                    self._send_json(200, state.start_sync_job(vid_fs, force=bool(body.get("force", False)), trigger="manual"))
                    return

                if path == "/api/integrations/feishu/disconnect":
                    self._send_json(200, state.disconnect_feishu_vault(vault_id=str(body.get("vault_id") or "")))
                    return

                if path == "/api/integrations/feishu/qr/start":
                    try:
                        self._send_json(
                            200,
                            state.start_feishu_qr_login(
                                domain=str(body.get("domain") or "feishu"),
                                connection_id=str(body.get("connection_id") or ""),
                            ),
                        )
                    except FeishuSyncError as exc:
                        code = {"auth": 401, "permission": 403, "not_found": 404, "protocol": 400, "rate_limit": 429}.get(exc.category, 502)
                        self._send_json(code, {"error": str(exc)})
                    return

                if path == "/api/integrations/feishu/qr/cancel":
                    self._send_json(200, state.cancel_feishu_qr_login(str(body.get("session_id") or "")))
                    return

                if path == "/api/integrations/dingtalk/install":
                    try:
                        self._send_json(200, state.install_dingtalk_cli(force=bool(body.get("force", False))))
                    except DwsError as exc:
                        self._send_json(502, {"error": str(exc)})
                    return

                if path == "/api/integrations/dingtalk/login/start":
                    try:
                        self._send_json(
                            200,
                            state.start_dingtalk_login(
                                mode=str(body.get("mode") or "device"),
                                intl=bool(body.get("intl", False)),
                                lang=str(body.get("lang") or "zh"),
                                remote_client=self._is_remote_http_client(),
                            ),
                        )
                    except DwsError as exc:
                        code = 409 if exc.reason == "dws_missing" else 502
                        self._send_json(code, {"error": str(exc)})
                    return

                if path == "/api/integrations/dingtalk/login/cancel":
                    sid_c = str(body.get("session_id") or "").strip()
                    try:
                        self._send_json(200, state.cancel_dingtalk_login(sid_c))
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    return

                if path == "/api/integrations/dingtalk/profile":
                    try:
                        self._send_json(200, state.set_dingtalk_profile(str(body.get("profile") or "")))
                    except ConflictError as exc:
                        self._send_json(409, {"error": str(exc), "code": exc.code})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if path == "/api/integrations/dingtalk/logout":
                    try:
                        self._send_json(
                            200,
                            state.logout_dingtalk(
                                profile=str(body.get("profile") or ""),
                                all_accounts=bool(body.get("all", False)),
                            ),
                        )
                    except DwsError as exc:
                        self._send_json(502, {"error": str(exc)})
                    return

                if path == "/api/integrations/dingtalk/connect":
                    try:
                        raw_sens = body.get("sensitive") if "sensitive" in body else None
                        if raw_sens is not None and not isinstance(raw_sens, bool):
                            raise ValueError("sensitive 必须为布尔值")
                        raw_egress = body.get("llm_egress") if "llm_egress" in body else None
                        if raw_egress is not None and not isinstance(raw_egress, str):
                            raise ValueError("llm_egress 必须为字符串")
                        self._send_json(
                            200,
                            state.connect_dingtalk_source(
                                source_type=str(body.get("source_type") or ""),
                                target_id=str(body.get("target_id") or ""),
                                name=str(body.get("name") or ""),
                                dt_filter=body.get("filter") if isinstance(body.get("filter"), dict) else None,
                                sync_now=bool(body.get("sync_now", True)),
                                async_sync=bool(body.get("async", True)),
                                sensitive=raw_sens,
                                llm_egress=raw_egress,
                            ),
                        )
                    except ConflictError as exc:
                        self._send_json(409, {"error": str(exc), "code": exc.code})
                    except DwsError as exc:
                        code = 401 if exc.category == "auth" else 502
                        self._send_json(code, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if path == "/api/integrations/dingtalk/privacy":
                    try:
                        raw_sens = body.get("sensitive") if "sensitive" in body else None
                        if raw_sens is not None and not isinstance(raw_sens, bool):
                            raise ValueError("sensitive 必须为布尔值")
                        raw_egress = body.get("llm_egress") if "llm_egress" in body else None
                        if raw_egress is not None and not isinstance(raw_egress, str):
                            raise ValueError("llm_egress 必须为字符串")
                        res_priv = state.set_dingtalk_vault_privacy(
                            str(body.get("vault_id") or ""),
                            sensitive=raw_sens,
                            llm_egress=raw_egress,
                        )
                        self._send_json(200 if res_priv.get("ok") else 500, res_priv)
                    except ConflictError as exc:
                        self._send_json(409, {"error": str(exc), "code": exc.code})
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                    except (ValueError, FileNotFoundError) as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if path == "/api/integrations/dingtalk/sync":
                    vid_dt = str(body.get("vault_id") or "").strip()
                    if not vid_dt:
                        self._send_json(400, {"error": "缺少 vault_id"})
                        return
                    try:
                        job_dt = state.start_sync_job(vid_dt, force=bool(body.get("force", False)), trigger="manual")
                        self._send_json(200, job_dt)
                    except ConflictError as exc:
                        self._send_json(409, {"error": str(exc), "code": exc.code})
                    return

                if path == "/api/integrations/dingtalk/schedule":
                    try:
                        st_sched = state.set_dingtalk_auto_sync(str(body.get("interval") or ""))
                        self._send_json(200, {"ok": True, "status": st_sched})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if path == "/api/integrations/dingtalk/chat-lookback":
                    try:
                        res_lb = state.update_dingtalk_chat_lookback(
                            str(body.get("vault_id") or ""),
                            body.get("days"),
                            resync=bool(body.get("resync", True)),
                        )
                        self._send_json(200, res_lb)
                    except ConflictError as exc:
                        self._send_json(409, {"error": str(exc), "code": exc.code})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if path == "/api/integrations/dingtalk/sync-all":
                    try:
                        res_all = state.trigger_dingtalk_sync_all(force=bool(body.get("force", False)))
                        self._send_json(200, res_all)
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    return

                if path == "/api/integrations/dingtalk/disconnect":
                    try:
                        self._send_json(
                            200,
                            state.disconnect_dingtalk_source(
                                vault_id=str(body.get("vault_id") or ""),
                                logout=bool(body.get("logout", False)),
                            ),
                        )
                    except KeyError as exc:
                        self._send_json(404, {"error": str(exc)})
                    return

                if path in {"/api/assistant/agent-ask", "/api/assistant/agent/ask"}:
                    self._handle_assistant_agent_ask(body=body)
                    return

                if path == "/api/assistant/research-plan":
                    self._handle_assistant_research_plan(body=body)
                    return

                if path == "/api/assistant/ask":
                    vid = str(body.get("vault_id") or "").strip()
                    q_str = str(body.get("question") or "").strip()
                    if not vid or not q_str:
                        self._send_json(400, {"error": "请提供知识库与问题"})
                        return
                    try:
                        rt, vcfg, _rec = state.prepare_assistant_ask(vid)
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                        return
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                    p_spec = body.get("principal_spec") if isinstance(body.get("principal_spec"), dict) else None
                    self._handle_assistant_ask(
                        body=body,
                        vault_id=vid,
                        question=q_str,
                        llm_runtime=rt,
                        vault_cfg=vcfg,
                        principal_spec=p_spec,
                    )
                    return

                if path == "/api/logs/clear":
                    deleted = state.telemetry.clear()
                    self._send_json(200, {"cleared": deleted})
                    return

                if path == "/api/network/pairing-code":
                    raw_urls = body.get("urls")
                    urls_ovr = [str(u) for u in raw_urls] if isinstance(raw_urls, list) else None
                    bound_tid = str(body.get("token_id") or "").strip() or None
                    req_egress = str(body.get("llm_egress_policy") or "").strip() or ("" if bound_tid else "allow")
                    res = state.create_pairing_ticket(
                        token_id=bound_tid,
                        allowed_vaults=body.get("allowed_vaults"),
                        groups=body.get("groups"),
                        llm_egress_policy=req_egress,
                        scopes=body.get("scopes"),
                        ttl_sec=int(body.get("ttl_sec") or 300),
                        auto_start_gateway=bool(body.get("auto_start_gateway", True)),
                        allow_loopback=bool(body.get("allow_loopback", False)),
                        urls_override=urls_ovr,
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/network/connect-code":
                    res = state.connect_with_pairing_code(
                        code=str(body.get("code") or ""),
                        client_label=str(body.get("client_label") or ""),
                        selected_remote_ids=body.get("remote_vault_ids"),
                        sync_clients=bool(body.get("sync_clients", False)),
                        allow_loopback=bool(body.get("allow_loopback", False)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/vaults/lint":
                    res = state.lint_registered_vault(str(body.get("vault_id") or ""))
                    self._send_json(200, res)
                    return

                if path == "/api/vaults/query":
                    res = state.query_registered_vault(
                        str(body.get("vault_id") or ""),
                        str(body.get("question") or ""),
                        max_tokens=body.get("max_tokens"),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/vaults/remove":
                    res = state.remove_vault_detailed(
                        str(body.get("vault_id") or ""),
                        cleanup_workspace=bool(body.get("cleanup_workspace", False)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/vaults/rename":
                    res = state.rename_vault_id(
                        str(body.get("old_id") or ""),
                        str(body.get("new_id") or ""),
                        sync_clients=bool(body.get("sync_clients", True)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/tokens/create":
                    res = state.create_token(
                        uid=str(body.get("uid") or ""),
                        label=str(body.get("label") or ""),
                        groups=body.get("groups"),
                        allowed_vaults=body.get("allowed_vaults"),
                        expires_at=str(body.get("expires_at") or ""),
                        llm_egress_policy=str(body.get("llm_egress_policy") or "").strip() or "allow",
                        scopes=body.get("scopes"),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/tokens/update":
                    ok = state.update_token(
                        str(body.get("id") or ""),
                        label=body.get("label"),
                        groups=body.get("groups"),
                        allowed_vaults=body.get("allowed_vaults"),
                        disabled=body.get("disabled"),
                        expires_at=body.get("expires_at") if "expires_at" in body else None,
                        llm_egress_policy=body.get("llm_egress_policy") if "llm_egress_policy" in body else None,
                        scopes=body.get("scopes") if "scopes" in body else None,
                    )
                    self._send_json(200, {"updated": ok})
                    return

                if path == "/api/network/ip-access/policy":
                    pol = state.save_ip_policy(
                        mode=body.get("mode") if "mode" in body else None,
                        allowed_ips=body.get("allowed_ips") if "allowed_ips" in body else None,
                        blocked_ips=body.get("blocked_ips") if "blocked_ips" in body else None,
                    )
                    self._send_json(200, {"policy": pol})
                    return

                if path == "/api/network/ip-access/action":
                    res = state.apply_ip_action(
                        ip=str(body.get("ip") or ""),
                        action=str(body.get("action") or ""),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/tokens/reveal":
                    res = state.reveal_token(str(body.get("id") or ""))
                    self._send_json(200, res)
                    return

                if path == "/api/tokens/rotate":
                    res = state.rotate_token(str(body.get("id") or ""))
                    self._send_json(200, res)
                    return

                if path == "/api/tokens/delete":
                    ok = state.delete_token(str(body.get("id") or ""))
                    self._send_json(200, {"deleted": ok})
                    return

                if path == "/api/acl/save":
                    saved = state.save_acl_rules(body.get("acl") or {})
                    self._send_json(200, {"acl": saved})
                    return

                if path == "/api/group-vaults/save":
                    res = state.save_group_vaults(body.get("group_vaults") or {})
                    self._send_json(200, res)
                    return

                if path == "/api/acl/simulate":
                    sim = state.simulate_acl(
                        token_id=str(body.get("token_id") or ""),
                        vault_id=str(body.get("vault_id") or ""),
                    )
                    self._send_json(200, sim)
                    return

                if path == "/api/remotes/probe":
                    res = probe_remote_gateway(
                        str(body.get("gateway_url") or ""),
                        str(body.get("token") or ""),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/remotes/connect":
                    res = state.connect_remote_gateway(
                        gateway_url=str(body.get("gateway_url") or ""),
                        token=str(body.get("token") or ""),
                        selected_remote_ids=body.get("remote_vault_ids"),
                        sync_clients=bool(body.get("sync_clients", True)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/remotes/update":
                    res = state.update_remote_vault(
                        str(body.get("vault_id") or ""),
                        gateway_url=body.get("gateway_url"),
                        token=body.get("token"),
                        sync_clients=bool(body.get("sync_clients", True)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/remotes/test":
                    res = state.test_remote_vault(str(body.get("vault_id") or ""))
                    self._send_json(200, res)
                    return

                if path == "/api/remotes/disconnect":
                    res = state.disconnect_remote_vault(
                        str(body.get("vault_id") or ""),
                        sync_clients=bool(body.get("sync_clients", True)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/remotes/reconnect":
                    res = state.reconnect_remote_vault(
                        str(body.get("vault_id") or ""),
                        sync_clients=bool(body.get("sync_clients", True)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/remotes/batch-disconnect":
                    raw_ids = body.get("vault_ids")
                    vids = raw_ids if isinstance(raw_ids, list) else []
                    res = state.batch_disconnect_remote_vaults(
                        vids,
                        sync_clients=bool(body.get("sync_clients", True)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/remotes/batch-reconnect":
                    raw_ids = body.get("vault_ids")
                    vids = raw_ids if isinstance(raw_ids, list) else []
                    res = state.batch_reconnect_remote_vaults(
                        vids,
                        sync_clients=bool(body.get("sync_clients", True)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/lan-gateway/start":
                    req_port = int(body["port"]) if body.get("port") is not None else 8090
                    res = state.start_lan_gateway(
                        host=str(body.get("host") or "0.0.0.0"),
                        port=req_port,
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/lan-gateway/stop":
                    res = state.stop_lan_gateway()
                    self._send_json(200, res)
                    return

                if path == "/api/clients/disconnect":
                    client_ids = [str(x) for x in (body.get("client_ids") or []) if str(x).strip()]
                    invalid_ids = [cid for cid in client_ids if cid not in CLIENT_BY_ID]
                    if invalid_ids:
                        raise ValueError(f"Unsupported client(s): {', '.join(invalid_ids)}")
                    disconnected = [
                        disconnect_client_mcp_config(cid, home=state.client_home, config_dir=state.config_dir)
                        for cid in client_ids
                    ]
                    self._send_json(200, {"results": disconnected})
                    return

                if path in {"/api/clients/preview", "/api/clients/sync"}:
                    mode = str(body.get("mode") or "auto")
                    raw_topo = str(body.get("topology") or "").strip().lower()
                    topo_opt = raw_topo if raw_topo in {"hub", "legacy"} else None
                    vault_ids = [str(x) for x in (body.get("vault_ids") or []) if str(x).strip()]
                    gw_base = str(body.get("gateway_url") or "").strip().rstrip("/")
                    if mode in {"http", "bridge"} and not gw_base:
                        gw_base = self._gateway_base_url().rstrip("/")
                    raw_tok = str(body.get("token") or "").strip()
                    inc_mem = body.get("include_memory")
                    inc_mem_opt = bool(inc_mem) if isinstance(inc_mem, bool) else None
                    remove_unlisted = bool(body.get("remove_unlisted_wctx", True))

                    desired = state.build_desired_client_servers(
                        vault_ids,
                        mode=mode,
                        gateway_url=gw_base,
                        token=raw_tok,
                        include_memory=inc_mem_opt,
                        topology=topo_opt,
                    )

                    if path == "/api/clients/preview":
                        cid = str(body.get("client_id") or "claude")
                        if cid not in CLIENT_BY_ID:
                            raise ValueError(f"Unsupported client '{cid}'")
                        snippet = render_client_snippet(cid, desired)
                        cpath = str(CLIENT_BY_ID[cid].config_path(state.client_home))
                        diff = preview_client_mcp_diff(
                            cid,
                            desired,
                            remove_unlisted_wctx=remove_unlisted,
                            home=state.client_home,
                        )
                        self._send_json(200, {
                            "client_id": cid,
                            "config_path": cpath,
                            "snippet": snippet,
                            "topology": topo_opt or state.get_client_mcp_topology(),
                            **diff,
                        })
                        return

                    if topo_opt is not None:
                        state.set_client_mcp_topology(topo_opt)
                    if inc_mem_opt is not None:
                        state.set_memory_mcp_enabled(inc_mem_opt)
                    client_ids = [str(x) for x in (body.get("client_ids") or []) if str(x).strip()]
                    invalid_ids = [cid for cid in client_ids if cid not in CLIENT_BY_ID]
                    if invalid_ids:
                        raise ValueError(f"Unsupported client(s): {', '.join(invalid_ids)}")
                    synced_results = [
                        sync_client_mcp_config(
                            cid,
                            desired,
                            remove_unlisted_wctx=remove_unlisted,
                            home=state.client_home,
                            config_dir=state.config_dir,
                        )
                        for cid in client_ids
                    ]
                    if synced_results:
                        state.record_clients_synced()
                    self._send_json(200, {"results": synced_results})
                    return

                if path == "/api/clients/reload-stale":
                    target_cids = [
                        c["id"]
                        for c in inspect_all_clients(home=state.client_home)
                        if c.get("installed") and c.get("configured_servers")
                    ]
                    desired = state.build_desired_client_servers(mode="stdio")
                    reload_results = [
                        sync_client_mcp_config(
                            cid,
                            desired,
                            remove_unlisted_wctx=True,
                            home=state.client_home,
                            config_dir=state.config_dir,
                        )
                        for cid in target_cids
                    ]
                    state.record_clients_synced()
                    self._send_json(
                        200,
                        {
                            "reloaded": target_cids,
                            "results": reload_results,
                            "mcp_engine_status": state.get_mcp_engine_status(),
                        },
                    )
                    return

                if path == "/api/memory/create":
                    res = state.create_memory(
                        str(body.get("vault_id") or ""),
                        text=str(body.get("text") or ""),
                        kind=str(body.get("kind") or "insight"),
                        scope=body.get("scope"),
                        project=str(body.get("project") or ""),
                        related_sources=body.get("related_sources") or [],
                        tags=body.get("tags") or [],
                        triggers=body.get("triggers") or [],
                        entities=body.get("entities") or [],
                        why=str(body.get("why") or ""),
                        pinned=body.get("pinned") if isinstance(body.get("pinned"), bool) else None,
                        expires_at=str(body.get("expires_at") or ""),
                        occurred_start=str(body.get("occurred_start") or ""),
                        occurred_end=str(body.get("occurred_end") or ""),
                        supersedes=str(body.get("supersedes") or ""),
                        auto_supersede=bool(body.get("auto_supersede", True)),
                        author=str(body.get("author") or "console"),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/memory/update":
                    res = state.update_memory(
                        str(body.get("vault_id") or ""),
                        str(body.get("note_id") or ""),
                        text=body.get("text"),
                        kind=body.get("kind"),
                        status=body.get("status"),
                        scope=body.get("scope"),
                        project=body.get("project"),
                        related_sources=body.get("related_sources"),
                        tags=body.get("tags"),
                        triggers=body.get("triggers"),
                        entities=body.get("entities"),
                        why=body.get("why"),
                        pinned=body.get("pinned") if isinstance(body.get("pinned"), bool) else None,
                        expires_at=body.get("expires_at"),
                        occurred_start=body.get("occurred_start"),
                        occurred_end=body.get("occurred_end"),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/memory/delete":
                    ok = state.delete_memory(
                        str(body.get("vault_id") or ""),
                        str(body.get("note_id") or ""),
                    )
                    self._send_json(200, {"deleted": ok})
                    return

                if path == "/api/memory/import":
                    raw_items = body.get("items") or []
                    if isinstance(raw_items, dict):
                        raw_items = raw_items.get("memories") or []
                    res = state.import_memories(
                        str(body.get("vault_id") or ""),
                        raw_items if isinstance(raw_items, list) else [],
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/memory/settings":
                    enabled = bool(body.get("memory_mcp_enabled", True))
                    res_s = state.set_memory_mcp_enabled(enabled)
                    sync_results: list[dict[str, Any]] = []
                    if body.get("sync_clients"):
                        desired = state.build_desired_client_servers(include_memory=enabled)
                        cids = [c["id"] for c in inspect_all_clients(home=state.client_home) if c["installed"]]
                        sync_results = [
                            sync_client_mcp_config(
                                cid,
                                desired,
                                remove_unlisted_wctx=True,
                                home=state.client_home,
                                config_dir=state.config_dir,
                            )
                            for cid in cids
                        ]
                        if sync_results:
                            state.record_clients_synced()
                    self._send_json(200, {**res_s, "sync_results": sync_results})
                    return

                if path == "/api/memory/lint":
                    res = state.lint_memories(
                        str(body.get("vault_id") or "__global__"),
                        apply_expire=bool(body.get("apply_expire", True)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/memory/project-status":
                    res = state.set_memory_project_status(
                        str(body.get("project") or ""),
                        str(body.get("status") or ""),
                        reason=str(body.get("reason") or ""),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/memory/conflict-resolve":
                    res = state.resolve_memory_conflict(
                        str(body.get("vault_id") or "__global__"),
                        str(body.get("conflict_id") or ""),
                        str(body.get("decision") or ""),
                        reason=str(body.get("reason") or ""),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/memory/portrait":
                    try:
                        res = state.generate_memory_portrait(
                            force=bool(body.get("force", False)),
                            dry_run=bool(body.get("dry_run", False)),
                            no_llm=bool(body.get("no_llm", False)),
                        )
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                        return
                    self._send_json(200, res)
                    return

                if path == "/api/memory/dream":
                    try:
                        res = state.dream_memories(
                            str(body.get("vault_id") or "__global__"),
                            dry_run=bool(body.get("dry_run", False)),
                            scope=body.get("scope"),
                            project=body.get("project"),
                        )
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                        return
                    self._send_json(200, res)
                    return

                if path == "/api/memory/autofill":
                    try:
                        res = state.autofill_memory(
                            str(body.get("vault_id") or "__global__"),
                            text=str(body.get("text") or ""),
                            scope=str(body.get("scope") or ""),
                            project=str(body.get("project") or ""),
                            existing_kind=str(body.get("existing_kind") or ""),
                        )
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                        return
                    self._send_json(200, res)
                    return

                if path == "/api/memory/enrich":
                    try:
                        res = state.enrich_memory(
                            str(body.get("vault_id") or "__global__"),
                            str(body.get("note_id") or ""),
                            auto_kind=bool(body.get("auto_kind", True)),
                            auto_pinned=bool(body.get("auto_pinned", True)),
                            overwrite_existing=bool(body.get("overwrite_existing", False)),
                        )
                    except PermissionError as exc:
                        self._send_json(403, {"error": str(exc)})
                        return
                    self._send_json(200, res)
                    return

                self._send_json(404, {"error": f"Unknown API endpoint: {path}"})
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
                return
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})

    return _HighBacklogHTTPServer((host, port), ConsoleHTTPHandler)


def run_console(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    config_dir: Path | str | None = None,
    extra_vault_specs: dict[str, Path] | None = None,
    open_browser: bool = True,
    allow_remote_admin: bool = False,
    sidecar: bool = False,
    watch_stdin_eof: bool = False,
) -> int:
    cfg_base = Path(config_dir or os.environ.get("WCTX_HOME") or (Path.home() / ".wiki-context")).expanduser().resolve()
    cfg_base.mkdir(parents=True, exist_ok=True)
    daemon_lock_path = cfg_base / "daemon.lock"

    # Single-instance check before binding ports
    try:
        lock_ctx = file_lock(daemon_lock_path, blocking=False, busy_message="Another console daemon is running")
        lock_ctx.__enter__()
    except RuntimeError:
        live = probe_live_daemon(cfg_base)
        if live and live.get("port"):
            live_port = int(live["port"])
            live_url = str(live.get("url") or f"http://127.0.0.1:{live_port}")
            if sidecar:
                print(f"WCTX_READY {live_port} {live.get('pid', os.getpid())}", flush=True)
            else:
                print(f"wiki-context Control Console already running at {live_url} (pid={live.get('pid')})", flush=True)
                if open_browser:
                    webbrowser.open(live_url)
            return 0
        # Stale lock fallback: wait briefly with blocking lock
        lock_ctx = file_lock(daemon_lock_path, blocking=True, timeout=5.0)
        lock_ctx.__enter__()

    shutdown_event = threading.Event()
    restart_requested = threading.Event()
    state: ConsoleState | None = None
    srv: _HighBacklogHTTPServer | None = None
    actual_port = port

    def _trigger_shutdown(*_args) -> None:
        if not shutdown_event.is_set():
            shutdown_event.set()
            if srv is not None:
                threading.Thread(target=srv.shutdown, daemon=True).start()

    def _request_restart() -> None:
        restart_requested.set()
        _trigger_shutdown()

    updater = WebUpdateManager(sidecar=sidecar, on_request_restart=_request_restart)
    try:
        state = ConsoleState(
            config_dir=cfg_base,
            extra_vault_specs=extra_vault_specs,
            defer_vault_hydration=sidecar,
        )
        srv = create_console_server(
            state,
            host=host,
            port=port,
            allow_remote_admin=allow_remote_admin,
            shutdown_event=shutdown_event,
            updater=updater,
        )
        actual_port = srv.server_address[1]
        lan_stat = state.get_lan_gateway_status()
        gw_port = int(lan_stat["port"]) if lan_stat.get("running") else None
        write_daemon_info(
            cfg_base,
            port=actual_port,
            mode="sidecar" if sidecar else "console",
            gateway_port=gw_port,
            instance_id=state.instance_id,
        )
        threading.Thread(
            target=state.auto_reload_after_upgrade,
            name="wctx-upgrade-reload",
            daemon=True,
        ).start()

        if threading.current_thread() is threading.main_thread():
            for sig_name in ("SIGINT", "SIGTERM"):
                sig = getattr(signal, sig_name, None)
                if sig is not None:
                    try:
                        signal.signal(sig, _trigger_shutdown)
                    except (ValueError, OSError):
                        pass

        if watch_stdin_eof:
            def _stdin_watchdog() -> None:
                try:
                    while not shutdown_event.is_set():
                        chunk = sys.stdin.buffer.read(1)
                        if not chunk:
                            break
                except Exception:
                    pass
                _trigger_shutdown()

            threading.Thread(target=_stdin_watchdog, name="wctx-stdin-watchdog", daemon=True).start()

        url = f"http://{'127.0.0.1' if host in {'0.0.0.0', '::'} else host}:{actual_port}"
        listen_url = f"http://{host}:{actual_port}"
        if allow_remote_admin and not _is_loopback_host(host):
            print(
                "[WARNING] Control Console admin routes (/api/*) have no user login password and are "
                f"currently bound to non-loopback host '{host}'. Place it behind an authenticated VPN/reverse proxy, "
                "or run `wctx gateway` for production multi-user serving (Bearer Token only, no admin UI).",
                file=sys.stderr,
                flush=True,
            )
        if sidecar:
            print(f"WCTX_READY {actual_port} {os.getpid()}", flush=True)
        else:
            addr_line = f"{listen_url} (local: {url})" if host in {"0.0.0.0", "::"} else url
            print(
                f"wiki-context Control Console & Gateway running at {addr_line}\n"
                f"  Config & Tokens : {state.config_dir}\n"
                f"  MCP HTTP Route  : {url}/mcp/<vault_id>",
                flush=True,
            )
        if open_browser and not sidecar:
            threading.Timer(0.35, lambda: webbrowser.open(url)).start()

        try:
            srv.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            pass
        finally:
            shutdown_event.set()
            srv.server_close()
    finally:
        clear_daemon_info(cfg_base)
        if state is not None:
            state.close()
        try:
            lock_ctx.__exit__(None, None, None)
        except Exception:
            pass
    if restart_requested.is_set() and os.name == "posix":
        restart_argv = build_restart_argv(
            host=host,
            port=actual_port,
            config_dir=cfg_base,
            allow_remote_admin=allow_remote_admin,
            watch_stdin_eof=watch_stdin_eof,
            extra_vault_specs=extra_vault_specs,
        )
        print(
            f"wiki-context updated; restarting in-place on {host}:{actual_port} (pid={os.getpid()})...",
            flush=True,
        )
        os.execv(sys.executable, [sys.executable, "-m", "wiki_context", *restart_argv])
    return 0

