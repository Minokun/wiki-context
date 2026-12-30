"""Unified Read-Only Knowledge Hub MCP Server (`wctx hub serve`).

Provides an O(1) tool surface (7 strictly read-only tools) across 100+ local,
DingTalk/ima-synced, and remote vaults while maintaining strict A2 separation
from `wiki-memory` (zero write/delete/memory-mutation tools, zero memory broker
fusion; only authorized, unexpired read-only Layer-4 `errata_pins` inline).
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .assistant import CancelToken
from .config import VaultConfig, compute_vault_policy_key, is_private_vault, normalize_domain_profile
from .context import (
    AccessPolicy,
    Principal,
    policy_for_vault,
    resolve_local_principal,
)
from .gateway import RESTRICTED_EGRESS, merge_llm_egress, resolve_vault_llm_egress
from .mcp_server import KBService, SUPPORTED_PROTOCOL_VERSIONS, scrub_secrets
from .memory import ReadOnlyVaultErrataReader, is_vault_private
from .remote_client import RemoteVaultClient
from .search import GlobalSQLiteBudget, IndexUnavailableError, tokenize_query
from .telemetry import apply_secret_scrub

MAX_STDIN_BYTES = 4 * 1024 * 1024
SNAPSHOT_DRAIN_SECONDS = 30.0
DEFAULT_MAX_LOADED_VAULTS = 16
DEFAULT_IDLE_TTL_SEC = 600.0
REAPER_INTERVAL_SEC = 5.0
MAX_CONTEXT_VAULTS = 4
AUTO_ROUTE_TAU_MIN = 18.0
AUTO_ROUTE_TOP_RATIO = 0.55
FUZZY_MATCH_MIN_RATIO = 0.72

_READ_ONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

HUB_TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "kb_discover",
        "description": "Discover registered knowledge vaults by topic, entity, or name. Excludes sensitive/restricted vaults by default.",
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Topic, entity, or vault name keywords."},
                "kind": {"type": "string", "enum": ["all", "local", "remote"]},
                "include_sensitive": {"type": "boolean", "description": "Include sensitive/only_local vaults (default false)."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "offset": {"type": "integer", "minimum": 0},
            },
        },
    },
    {
        "name": "kb_context",
        "description": "Primary standalone read-only retrieval across one or more vaults (omit `vaults` to auto-route among non-sensitive vaults).",
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "Full natural-language question."},
                "vaults": {"type": "array", "items": {"type": "string"}, "maxItems": 4, "description": "Target vault IDs/names; omit or ['auto'] for auto-routing."},
                "focus_terms": {"type": "array", "items": {"type": "string"}},
                "expanded_terms": {"type": "array", "items": {"type": "string"}},
                "max_tokens": {"type": "integer", "minimum": 1000, "maximum": 8000},
                "expand_hops": {"type": "integer", "enum": [0, 1]},
                "omit_query": {"type": "boolean"},
            },
            "required": ["question"],
        },
    },
    {
        "name": "kb_search",
        "description": "Exact keyword BM25/FTS5 probe in a single vault when `kb_context` needs lexical verification.",
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
        "inputSchema": {
            "type": "object",
            "properties": {
                "vault": {"type": "string"},
                "query": {"type": "string"},
                "k": {"type": "integer", "minimum": 1, "maximum": 20},
                "kind": {"type": "string", "enum": ["section", "page", "wiki"]},
            },
            "required": ["vault", "query"],
        },
    },
    {
        "name": "kb_read",
        "description": "Read sandboxed document lines, outline, or PDF page text from a vault.",
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
        "inputSchema": {
            "type": "object",
            "properties": {
                "vault": {"type": "string"},
                "source": {"type": "string"},
                "mode": {"type": "string", "enum": ["lines", "outline"]},
                "start": {"type": "integer", "minimum": 1},
                "end": {"type": "integer", "minimum": 1},
                "page_num": {"type": "integer", "minimum": 0},
            },
            "required": ["vault", "source"],
        },
    },
    {
        "name": "kb_list",
        "description": "List documents inside a single vault (use `sort_by='recent'` for newest files).",
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
        "inputSchema": {
            "type": "object",
            "properties": {
                "vault": {"type": "string"},
                "filter": {"type": "string"},
                "sort_by": {"type": "string", "enum": ["path", "recent"]},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "required": ["vault"],
        },
    },
    {
        "name": "kb_inspect_visual",
        "description": (
            "Inspect standalone image, Markdown-embedded image, rendered PDF page (`asset='page-001.png'`), "
            "or Axure RP `.rp` prototype (`asset='page-001.png' | 'page-001.svg' | 'page-001.html' | 'prototype.html'`, or page title)."
        ),
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
        "inputSchema": {
            "type": "object",
            "properties": {
                "vault": {"type": "string"},
                "source": {"type": "string"},
                "asset": {"type": "string"},
            },
            "required": ["vault", "source"],
        },
    },
    {
        "name": "kb_status",
        "description": "Inspect Hub health, FD budget, and vault registry; pass `vault` for single-vault index and errata status.",
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
        "inputSchema": {
            "type": "object",
            "properties": {
                "vault": {"type": "string"},
            },
        },
    },
]

_HUB_TOOL_NAMES = frozenset(t["name"] for t in HUB_TOOLS_SPEC)
_RESTRICTED_EGRESS = RESTRICTED_EGRESS
_merge_egress_values = merge_llm_egress

_CONCEPT_NOTE_SCRUB_RES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"概念「[^」]*」"), "部分提问概念"),
    (re.compile(r"关于「[^」]*」"), "关于部分子主题"),
    (re.compile(r"Concept\(s\) \[[^\]]*\]"), "Some query concept(s)"),
    (re.compile(r"facet\(s\) \[[^\]]*\]"), "Some in-vault facet(s)"),
)


def _scrub_boundary_note_concepts(note: str) -> str:
    cleaned = str(note or "")
    for pat, repl in _CONCEPT_NOTE_SCRUB_RES:
        cleaned = pat.sub(repl, cleaned)
    return cleaned


def _default_hub_config_dir(config_dir: Path | str | None = None) -> Path:
    if config_dir is not None and str(config_dir).strip():
        return Path(config_dir).expanduser().resolve()
    env = (os.environ.get("WCTX_HUB_CONFIG_DIR") or os.environ.get("WCTX_HOME") or "").strip()
    return Path(env or (Path.home() / ".wiki-context")).expanduser().resolve()


def _extract_tokens(text: str) -> list[str]:
    clean = (text or "").strip().lower()
    if not clean:
        return []
    toks = [str(t) for t in (tokenize_query(clean)[0] or ())]
    if not toks:
        toks = [t for t in re.split(r"[\s,，;；/、]+", clean) if t]
    return list(dict.fromkeys(toks))


def _norm_key(s: str) -> str:
    return re.sub(r"[\s_\-]+", "", (s or "").strip().lower())


def _safe_mtime_sig(path: Path) -> tuple[int, int, int]:
    try:
        st = os.lstat(path)
        return (int(st.st_mtime_ns), int(st.st_size), int(st.st_ino))
    except FileNotFoundError:
        return (0, 0, 0)
    except OSError:
        return (-1, -1, -1)


@dataclass
class VaultRegistryEntry:
    vault_id: str
    name: str
    kind: str  # "local" | "remote"
    path: str = ""
    gateway_url: str = ""
    remote_vault_id: str = ""
    sensitive: bool = False
    vault_llm_egress: str = ""
    cached_supports_search: bool | None = None
    domain_profile: dict[str, Any] = field(default_factory=dict)
    manual_description: str = ""
    status: str = "online"


class VaultRegistry:
    """Read-only hot-reloading registry over `console.json` and `remotes.json`."""

    def __init__(self, config_dir: Path):
        self.config_dir = config_dir
        self._lock = threading.Lock()
        self._last_sig: tuple[tuple[int, int, int], tuple[int, int, int]] | None = None
        self._entries: dict[str, VaultRegistryEntry] = {}
        self._probeable_remotes: list[VaultRegistryEntry] = []
        self._warning: str = ""

    def probeable_remotes(self) -> list[VaultRegistryEntry]:
        self.reload_if_needed()
        with self._lock:
            return list(self._probeable_remotes)

    def reload_if_needed(self) -> tuple[dict[str, VaultRegistryEntry], str]:
        console_p = self.config_dir / "console.json"
        remotes_p = self.config_dir / "remotes.json"
        sig = (_safe_mtime_sig(console_p), _safe_mtime_sig(remotes_p))
        with self._lock:
            if self._last_sig == sig:
                return dict(self._entries), self._warning

        entries: dict[str, VaultRegistryEntry] = {}
        probeable_remotes: list[VaultRegistryEntry] = []
        warning = ""
        if console_p.is_file():
            try:
                data = json.loads(console_p.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("console.json must be an object")
                for raw in data.get("vaults") or ():
                    if not isinstance(raw, dict):
                        continue
                    vid = str(raw.get("id") or "").strip()
                    if not vid:
                        continue
                    kind = str(raw.get("kind") or "local").strip().lower()
                    name = str(raw.get("name") or vid).strip() or vid
                    prof = normalize_domain_profile(raw.get("domain_profile"), preserve_meta=True) if isinstance(raw.get("domain_profile"), dict) else {}
                    manual_desc = str(raw.get("manual_description") or "").strip()
                    if kind == "remote":
                        if bool(raw.get("disconnected")):
                            continue
                        egress = str(raw.get("cached_vault_llm_egress") or raw.get("cached_llm_egress") or raw.get("llm_egress") or "undeclared").strip().lower()
                        sup_s = raw.get("cached_supports_search")
                        rem_entry = VaultRegistryEntry(
                            vault_id=vid,
                            name=name,
                            kind="remote",
                            gateway_url=str(raw.get("gateway_url") or "").strip().rstrip("/"),
                            remote_vault_id=str(raw.get("remote_vault_id") or vid).strip(),
                            sensitive=bool(raw.get("sensitive") is True),
                            vault_llm_egress=egress,
                            cached_supports_search=sup_s if isinstance(sup_s, bool) else None,
                            domain_profile=prof,
                            manual_description=manual_desc,
                            status=str(raw.get("status") or "online"),
                        )
                        probeable_remotes.append(rem_entry)
                        if bool(raw.get("access_revoked")):
                            continue
                        entries[vid] = rem_entry
                    else:
                        vpath_s = str(raw.get("path") or "").strip()
                        if not vpath_s:
                            continue
                        entries[vid] = VaultRegistryEntry(
                            vault_id=vid,
                            name=name,
                            kind="local",
                            path=str(Path(vpath_s).expanduser()),
                            sensitive=bool(raw.get("sensitive") is True),
                            vault_llm_egress=str(raw.get("llm_egress") or "").strip().lower(),
                            domain_profile=prof,
                            manual_description=manual_desc,
                        )
            except (OSError, ValueError) as exc:
                warning = f"console.json reload failed (keeping LKG): {exc}"
                with self._lock:
                    self._warning = warning
                    return dict(self._entries), self._warning

        with self._lock:
            self._last_sig = sig
            self._entries = entries
            self._probeable_remotes = probeable_remotes
            self._warning = warning
            return dict(entries), warning


@dataclass
class HubVaultHandle:
    """Immutable-config vault handle with atomic in-flight refcounting for safe retirement."""

    vault_id: str
    cfg: VaultConfig
    policy: AccessPolicy
    policy_key: tuple[int, int, int, str]
    service: KBService
    index_warning: str = ""
    last_used_ts: float = field(default_factory=time.monotonic)
    retired_at: float | None = None
    _ref_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _in_flight: int = field(default=0, init=False, repr=False)

    def acquire(self) -> None:
        with self._ref_lock:
            self._in_flight += 1
            self.last_used_ts = time.monotonic()

    def release(self) -> None:
        with self._ref_lock:
            if self._in_flight > 0:
                self._in_flight -= 1

    def in_flight(self) -> int:
        with self._ref_lock:
            return self._in_flight

    def shrink_idle(self, max_keep: int = 0) -> int:
        snap = self.service._snapshot
        if snap is None:
            return 0
        return snap.index.shrink_idle(max_keep)

    def close(self) -> None:
        self.service.close()


class KBHubService:
    """Service layer backing `wctx hub serve` (strictly read-only multi-vault MCP)."""

    def __init__(
        self,
        config_dir: Path | str | None = None,
        *,
        max_loaded_vaults: int = DEFAULT_MAX_LOADED_VAULTS,
        idle_ttl_sec: float = DEFAULT_IDLE_TTL_SEC,
        sqlite_budget: GlobalSQLiteBudget | None = None,
        remote_client: Any = None,
        start_reaper: bool = True,
        auto_discover_remotes: bool = True,
        remote_discover_ttl_sec: float = 60.0,
    ):
        self.config_dir = _default_hub_config_dir(config_dir)
        self.registry = VaultRegistry(self.config_dir)
        self.sqlite_budget = sqlite_budget or GlobalSQLiteBudget()
        self.sqlite_budget.set_pressure_callback(self._reclaim_under_pressure)
        self.max_loaded_vaults = max(
            1,
            min(int(max_loaded_vaults), self.sqlite_budget.max_loaded_vaults_cap),
        )
        self.idle_ttl_sec = max(10.0, float(idle_ttl_sec))
        self.errata_reader = ReadOnlyVaultErrataReader(
            open_cap=self.sqlite_budget.errata_open_cap,
            scrub_fn=scrub_secrets,
        )
        self._custom_remote_client = remote_client is not None
        self._remote_client = (
            remote_client
            if remote_client is not None
            else RemoteVaultClient(self.config_dir, socket_cap=self.sqlite_budget.remote_socket_cap)
        )
        self._auto_discover_remotes = bool(auto_discover_remotes)
        self._remote_discover_ttl_sec = max(1.0, float(remote_discover_ttl_sec))
        self._remote_discover_lock = threading.Lock()
        self._last_remote_discover_ts: float = 0.0
        self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="wctx-hub")

        self._handle_lock = threading.Lock()
        self._handles: OrderedDict[str, HubVaultHandle] = OrderedDict()
        self._retired: list[HubVaultHandle] = []
        self._policy_blocks: dict[str, tuple[tuple[int, int, int, str] | None, str, str]] = {}
        self._closed = False
        self._stop_event = threading.Event()
        self._reaper_thread: threading.Thread | None = None
        if start_reaper:
            self._reaper_thread = threading.Thread(
                target=self._reaper_loop,
                name="wctx-hub-reaper",
                daemon=True,
            )
            self._reaper_thread.start()

    def _reaper_loop(self) -> None:
        while not self._stop_event.wait(REAPER_INTERVAL_SEC):
            self.run_reaper_once()

    def _reclaim_under_pressure(self) -> int:
        freed = 0
        with self._handle_lock:
            retired_snap = list(self._retired)
            active_snap = list(self._handles.values())
        for h in retired_snap:
            freed += h.shrink_idle(0)
        for h in active_snap:
            freed += h.shrink_idle(0)
        freed += self.run_reaper_once(pressure=True)
        return freed

    def run_reaper_once(self, *, pressure: bool = False) -> int:
        now = time.monotonic()
        to_close: list[HubVaultHandle] = []
        evicted_idle: list[HubVaultHandle] = []
        with self._handle_lock:
            # Evict idle active handles beyond TTL
            for vid in list(self._handles.keys()):
                h = self._handles[vid]
                if (now - h.last_used_ts) > self.idle_ttl_sec and h.in_flight() == 0:
                    self._handles.pop(vid, None)
                    h.retired_at = now
                    evicted_idle.append(h)
            self._retired.extend(evicted_idle)

            still_retired: list[HubVaultHandle] = []
            for h in self._retired:
                if h.in_flight() > 0:
                    try:
                        h.shrink_idle(0)
                    except Exception:
                        pass
                    still_retired.append(h)
                    continue
                age = now - (h.retired_at if h.retired_at is not None else now)
                if age >= SNAPSHOT_DRAIN_SECONDS or pressure:
                    to_close.append(h)
                else:
                    still_retired.append(h)
            self._retired = still_retired

        for h in to_close:
            try:
                h.close()
            except Exception:
                pass
        return len(to_close)

    def close(self) -> None:
        with self._handle_lock:
            if self._closed:
                return
            self._closed = True
            self._stop_event.set()
            handles = list(self._handles.values()) + list(self._retired)
            self._handles.clear()
            self._retired.clear()
        if self._reaper_thread is not None:
            self._reaper_thread.join(timeout=1.0)
        self._executor.shutdown(wait=False, cancel_futures=True)
        for h in handles:
            try:
                h.close()
            except Exception:
                pass

    def __enter__(self) -> KBHubService:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def build_server_instructions(self) -> str:
        return (
            "Unified read-only knowledge hub (wiki-kb / wiki-context). Zero write/memory tools live here; "
            "all personal, project, and vault-scoped memory/errata writes belong exclusively to `wiki-memory`.\n"
            "- Use `kb_context` directly (omit `vaults` for auto-routing across non-sensitive vaults, or pass "
            "`vaults=[...]` up to 4). Call `kb_discover` when unsure which vault holds a topic.\n"
            "- Use `kb_read` (supports `mode='outline'` and 0-based `page_num`) for deeper reading, "
            "`kb_inspect_visual` for images/PDF pages/Axure `.rp` prototypes (`page-001.png`, `page-001.svg`, `prototype.html`), "
            "and `kb_search`/`kb_list` only when needed."
        )

    def _inspect_local_policy(
        self,
        entry: VaultRegistryEntry,
    ) -> tuple[VaultConfig | None, tuple[int, int, int, str] | None, Principal | None, dict[str, Any], str, str]:
        vpath = Path(entry.path).expanduser()
        if not vpath.is_dir():
            return None, None, None, {}, "POLICY_UNAVAILABLE", f"Vault directory missing: {entry.path}"
        try:
            cfg = VaultConfig.load(vpath, strict=True)
            pkey = compute_vault_policy_key(vpath, cfg)
        except Exception as exc:
            return None, None, None, {}, "POLICY_UNAVAILABLE", f"Invalid or unreadable vault config: {exc}"
        principal, pmeta = resolve_local_principal(cfg, self.config_dir)
        is_priv = is_private_vault(cfg, vault_id=entry.vault_id, config_dir=self.config_dir)
        if is_priv and (not pmeta["explicit_uid"] or os.environ.get("WCTX_INTERNAL_MODEL") != "1"):
            return (
                cfg,
                pkey,
                principal,
                pmeta,
                "SENSITIVE_GUARD_REQUIRED",
                f"Vault '{entry.vault_id}' is sensitive/private; explicit WCTX_USER and WCTX_INTERNAL_MODEL=1 required",
            )
        return cfg, pkey, principal, pmeta, "", ""

    def _retire_handle_locked(self, vid: str) -> None:
        old = self._handles.pop(vid, None)
        if old is not None:
            old.retired_at = time.monotonic()
            self._retired.append(old)

    def _record_policy_block(
        self,
        vid: str,
        pkey: tuple[int, int, int, str] | None,
        err_code: str,
        err_msg: str,
    ) -> None:
        with self._handle_lock:
            self._retire_handle_locked(vid)
            self._policy_blocks[vid] = (pkey, err_code, err_msg)

    def _acquire_local_handle(
        self,
        entry: VaultRegistryEntry,
    ) -> tuple[HubVaultHandle | None, Principal | None, dict[str, Any], str, str]:
        vid = entry.vault_id
        cfg, pkey, principal, pmeta, err_code, err_msg = self._inspect_local_policy(entry)
        if err_code or cfg is None or pkey is None or principal is None:
            # Strict fail-closed: retire any existing handle immediately; never retain LKG on policy/config errors.
            self._record_policy_block(vid, pkey, err_code, err_msg)
            return None, principal, pmeta, err_code, err_msg

        now = time.monotonic()
        with self._handle_lock:
            self._policy_blocks.pop(vid, None)
            existing = self._handles.get(vid)
            if existing is not None and existing.policy_key == pkey:
                existing.acquire()
                self._handles.move_to_end(vid)
                return existing, principal, pmeta, "", ""
            if existing is not None:
                self._retire_handle_locked(vid)

        # Build immutable replacement outside the handle lock
        pol = policy_for_vault(cfg)
        pool_sz = self.sqlite_budget.per_vault_pool_size(self.max_loaded_vaults)
        cache_bytes = self.sqlite_budget.unit_cache_bytes_for(self.max_loaded_vaults)
        svc = KBService(
            cfg.root,
            cfg=cfg,
            policy=pol,
            local_memory=False,
            enforce_sensitive_env=False,
            read_only_errata_only=True,
            errata_reader=self.errata_reader,
            vault_id=vid,
            sqlite_budget=self.sqlite_budget,
            pool_size=pool_sz,
            unit_cache_max_bytes=cache_bytes,
            config_dir=self.config_dir,
        )
        handle = HubVaultHandle(
            vault_id=vid,
            cfg=cfg,
            policy=pol,
            policy_key=pkey,
            service=svc,
            index_warning=svc._snapshot_error or "",
            last_used_ts=now,
        )
        handle.acquire()
        duplicate_to_close: HubVaultHandle | None = None
        with self._handle_lock:
            existing = self._handles.get(vid)
            if existing is not None and existing.policy_key == pkey:
                existing.acquire()
                self._handles.move_to_end(vid)
                duplicate_to_close = handle
                handle = existing
            else:
                if existing is not None:
                    self._retire_handle_locked(vid)
                self._handles[vid] = handle
                self._handles.move_to_end(vid)
            while len(self._handles) > self.max_loaded_vaults:
                evict_vid, evict_h = self._handles.popitem(last=False)
                if evict_vid == vid:
                    self._handles[vid] = evict_h
                    break
                evict_h.retired_at = now
                self._retired.append(evict_h)
        if duplicate_to_close is not None:
            try:
                duplicate_to_close.close()
            except Exception:
                pass
        return handle, principal, pmeta, "", ""

    def _score_entry(self, entry: VaultRegistryEntry, query: str, q_tokens: list[str], *, cfg: VaultConfig | None = None) -> float:
        if not query:
            return 0.0
        q_low = query.strip().lower()
        q_norm = _norm_key(query)
        id_norm = _norm_key(entry.vault_id)
        name = (cfg.name if cfg is not None else entry.name) or entry.vault_id
        name_norm = _norm_key(name)

        score = 0.0
        if q_norm == id_norm or q_norm == name_norm:
            score += 100.0
        elif q_norm and (
            id_norm.startswith(q_norm)
            or name_norm.startswith(q_norm)
            or q_norm in id_norm
            or q_norm in name_norm
        ):
            score += 60.0
        else:
            r_id = SequenceMatcher(None, q_norm, id_norm).ratio() if (q_norm and id_norm) else 0.0
            r_nm = SequenceMatcher(None, q_norm, name_norm).ratio() if (q_norm and name_norm) else 0.0
            best_r = max(r_id, r_nm)
            if best_r >= FUZZY_MATCH_MIN_RATIO:
                score += 30.0 * best_r

        raw_prof = cfg.domain_profile if (cfg is not None and cfg.domain_profile) else entry.domain_profile
        prof = normalize_domain_profile(raw_prof, preserve_meta=True) if isinstance(raw_prof, dict) else {}
        hints = [str(x).strip().lower() for x in (prof.get("entity_hints") or ()) if str(x).strip()]
        domain_text = f"{prof.get('domain') or ''} {entry.manual_description or ''}".lower()
        tips_text = str(prof.get("query_tips") or "").lower()
        excl_text = str(prof.get("exclusion_hint") or "").lower()
        top_dirs = " ".join(str(x).lower() for x in (prof.get("top_dirs_at_gen") or ()))

        if hints:
            hint_blob = " ".join(hints)
            h_hits = sum(1 for t in q_tokens if t in hint_blob)
            score += min(54.0, 18.0 * h_hits)
        if domain_text.strip():
            d_hits = sum(1 for t in q_tokens if t in domain_text)
            score += min(40.0, 10.0 * d_hits)
        if tips_text.strip():
            t_hits = sum(1 for t in q_tokens if t in tips_text)
            score += 4.0 * t_hits
        if not prof.get("domain") and top_dirs:
            td_hits = sum(1 for t in q_tokens if t in top_dirs)
            score += min(30.0, 10.0 * td_hits)
        if excl_text and any(t in excl_text for t in q_tokens):
            score -= 20.0
        if q_low and q_low in domain_text and score < 10.0:
            score += 10.0
        return round(score, 3)

    def _entry_security_meta(
        self,
        entry: VaultRegistryEntry,
    ) -> tuple[VaultConfig | None, str, bool, str, str]:
        """Return `(cfg, vault_llm_egress, is_sensitive, block_code, block_msg)`."""
        if entry.kind == "remote":
            v_egress = entry.vault_llm_egress or "undeclared"
            is_sens = bool(entry.sensitive or v_egress in _RESTRICTED_EGRESS)
            return None, v_egress, is_sens, "", ""
        cfg, pkey, _prin, pmeta, err_code, err_msg = self._inspect_local_policy(entry)
        if cfg is None:
            self._record_policy_block(entry.vault_id, pkey, err_code, err_msg)
            return None, "forbid", True, err_code, err_msg
        is_sens = is_private_vault(cfg, vault_id=entry.vault_id, config_dir=self.config_dir)
        v_egress = resolve_vault_llm_egress(cfg.llm_egress, vault_sensitive=is_sens)
        acl_restricted = bool(pmeta.get("acl_restricted"))
        if err_code:
            self._record_policy_block(entry.vault_id, pkey, err_code, err_msg)
            return cfg, v_egress, is_sens, err_code, err_msg
        if acl_restricted:
            return cfg, v_egress, is_sens, "ACL_GROUPS_REQUIRED", "Explicit principal groups required for ACL vault"
        return cfg, v_egress, is_sens, "", ""

    def _maybe_autodiscover_remotes(self, *, force: bool = False) -> bool:
        if not self._auto_discover_remotes:
            return False
        remote_entries = [e for e in self.registry.probeable_remotes() if e.gateway_url]
        if not remote_entries:
            return False
        now = time.monotonic()
        with self._remote_discover_lock:
            min_gap = min(5.0, self._remote_discover_ttl_sec) if force else self._remote_discover_ttl_sec
            if self._last_remote_discover_ts > 0.0 and (now - self._last_remote_discover_ts) < min_gap:
                return False
            self._last_remote_discover_ts = now
        try:
            from .console import reconcile_remote_gateways_in_config

            pre_probed: dict[tuple[str, str], tuple[dict[str, Any] | None, str]] | None = None
            if self._custom_remote_client and self._remote_client is not None:
                rem_file = self.config_dir / "remotes.json"
                creds: dict[str, Any] = {}
                if rem_file.is_file():
                    try:
                        rdata = json.loads(rem_file.read_text(encoding="utf-8"))
                        if isinstance(rdata, dict) and isinstance(rdata.get("credentials"), dict):
                            creds = rdata["credentials"]
                    except (OSError, ValueError):
                        creds = {}
                probe_fn = getattr(self._remote_client, "probe_vaults", None)
                if callable(probe_fn):
                    pre_probed = {}
                    for re_ent in remote_entries:
                        tok_row = creds.get(re_ent.vault_id) if isinstance(creds.get(re_ent.vault_id), dict) else {}
                        tok = str((tok_row or {}).get("token") or "").strip()
                        if not tok or (re_ent.gateway_url, tok) in pre_probed:
                            continue
                        try:
                            vmap = probe_fn(re_ent.gateway_url, tok, force=force)
                            vrows = [
                                {
                                    **dict(v),
                                    "remote_vault_id": str(v.get("remote_vault_id") or v.get("id") or vid),
                                    "name": str(v.get("name") or vid),
                                    "layout": str(v.get("layout") or "zh"),
                                    "docs": int(v.get("docs") or 0),
                                    "sections": int(v.get("sections") or 0),
                                }
                                for vid, v in (vmap or {}).items()
                                if isinstance(v, dict)
                            ]
                            pre_probed[(re_ent.gateway_url, tok)] = ({"uid": "", "groups": [], "vaults": vrows}, "")
                        except Exception as exc:
                            pre_probed[(re_ent.gateway_url, tok)] = (None, str(exc))

            res = reconcile_remote_gateways_in_config(
                self.config_dir,
                pre_probed=pre_probed,
                timeout=2.0,
            )
            return bool(res.get("added") or res.get("revoked") or res.get("restored"))
        except Exception:
            return False

    def tool_discover(self, args: dict[str, Any]) -> dict[str, Any]:
        self._maybe_autodiscover_remotes()
        entries, reg_warn = self.registry.reload_if_needed()
        query = str(args.get("query") or "").strip()
        kind_f = str(args.get("kind") or "all").strip().lower()
        include_sensitive = bool(args.get("include_sensitive"))
        limit = max(1, min(int(args.get("limit") or 20), 50))
        offset = max(0, int(args.get("offset") or 0))
        q_tokens = _extract_tokens(query)

        rows: list[dict[str, Any]] = []
        isolated_count = 0
        for entry in entries.values():
            if kind_f in {"local", "remote"} and entry.kind != kind_f:
                continue
            cfg, v_egress, is_sens, blk_code, _blk_msg = self._entry_security_meta(entry)
            is_restricted = is_sens or (v_egress in _RESTRICTED_EGRESS) or (blk_code == "POLICY_UNAVAILABLE")
            if is_restricted and not include_sensitive:
                isolated_count += 1
                continue
            sc = self._score_entry(entry, query, q_tokens, cfg=cfg)
            prof = normalize_domain_profile(
                cfg.domain_profile if (cfg is not None and cfg.domain_profile) else entry.domain_profile,
                preserve_meta=False,
            )
            eff_egress = _merge_egress_values(v_egress, vault_sensitive=is_sens)
            rows.append({
                "id": entry.vault_id,
                "name": (cfg.name if cfg is not None else entry.name) or entry.vault_id,
                "kind": entry.kind,
                "score": sc,
                "domain": str(prof.get("domain") or ""),
                "entity_hints": list(prof.get("entity_hints") or ()),
                "manual_description": entry.manual_description,
                "sensitive": is_sens,
                "vault_llm_egress": v_egress,
                "llm_egress": eff_egress,
                "acl_restricted": blk_code == "ACL_GROUPS_REQUIRED",
                "status": "blocked" if blk_code else entry.status,
                **({"blocked_code": blk_code} if blk_code else {}),
            })

        rows.sort(key=lambda r: (-float(r["score"]), r["id"]))
        total = len(rows)
        paged = rows[offset : offset + limit]
        out: dict[str, Any] = {
            "total": total,
            "offset": offset,
            "limit": limit,
            "isolated_vaults_count": isolated_count,
            "vaults": paged,
        }
        if reg_warn:
            out["registry_warning"] = reg_warn
        return out

    def _resolve_explicit_vault(
        self,
        raw_name: str,
        entries: dict[str, VaultRegistryEntry],
    ) -> tuple[VaultRegistryEntry | None, list[str], str]:
        target = (raw_name or "").strip()
        if not target:
            return None, [], "Empty vault name"
        if target in entries:
            return entries[target], [], ""
        t_norm = _norm_key(target)
        exact_names = [e for e in entries.values() if _norm_key(e.name) == t_norm or _norm_key(e.vault_id) == t_norm]
        if len(exact_names) == 1:
            return exact_names[0], [], ""
        if len(exact_names) > 1:
            return None, [e.vault_id for e in exact_names], "AMBIGUOUS_VAULT"
        fuzzy: list[tuple[float, VaultRegistryEntry]] = []
        for e in entries.values():
            r = max(
                SequenceMatcher(None, t_norm, _norm_key(e.vault_id)).ratio(),
                SequenceMatcher(None, t_norm, _norm_key(e.name)).ratio(),
            )
            if r >= FUZZY_MATCH_MIN_RATIO:
                fuzzy.append((r, e))
        fuzzy.sort(key=lambda x: (-x[0], x[1].vault_id))
        if len(fuzzy) == 1:
            return fuzzy[0][1], [], ""
        if len(fuzzy) > 1:
            return None, [e.vault_id for _, e in fuzzy[:5]], "AMBIGUOUS_VAULT"
        return None, [], "VAULT_NOT_FOUND"

    @staticmethod
    def _validate_pool_mutex(metas: list[dict[str, Any]]) -> tuple[bool, str, str, bool]:
        local_sens = any(
            m["kind"] == "local" and (m["sensitive"] or m["vault_llm_egress"] in _RESTRICTED_EGRESS)
            for m in metas
        )
        remote_sens = [
            m for m in metas
            if m["kind"] == "remote" and (m["sensitive"] or m["vault_llm_egress"] in _RESTRICTED_EGRESS)
        ]
        any_remote = any(m["kind"] == "remote" for m in metas)
        if local_sens and any_remote:
            return False, "POOL_ISOLATION", "Local sensitive/restricted vault cannot be mixed with remote vaults", True
        if remote_sens and len(metas) > 1:
            if any(m["kind"] == "remote" and m["id"] != remote_sens[0]["id"] for m in metas) or local_sens:
                return False, "POOL_ISOLATION", "Remote sensitive/restricted vault cannot be mixed across pools", True
        eff = _merge_egress_values(*(m["vault_llm_egress"] for m in metas), vault_sensitive=(local_sens or bool(remote_sens)))
        force_omit = bool(local_sens or remote_sens or eff in _RESTRICTED_EGRESS)
        return True, "", eff, force_omit

    def tool_context(self, args: dict[str, Any], *, cancel_token: CancelToken | None = None) -> dict[str, Any]:
        args = dict(args or {})
        args.pop("user", None)
        args.pop("groups", None)
        question = str(args.get("question") or "").strip()
        if not question:
            return {"error": "question must not be empty"}

        self._maybe_autodiscover_remotes()
        entries, reg_warn = self.registry.reload_if_needed()
        raw_vaults = args.get("vaults")
        explicit_mode = isinstance(raw_vaults, list) and len(raw_vaults) > 0 and not (
            len(raw_vaults) == 1 and str(raw_vaults[0]).strip().lower() == "auto"
        )

        chosen_entries: list[tuple[VaultRegistryEntry, float]] = []
        if explicit_mode:
            if len(raw_vaults) > MAX_CONTEXT_VAULTS:
                return {"error": f"At most {MAX_CONTEXT_VAULTS} vaults may be queried per call", "code": "TOO_MANY_VAULTS"}
            seen_vids: set[str] = set()
            did_force_discover = False
            for rv in raw_vaults:
                ent, cands, code = self._resolve_explicit_vault(str(rv), entries)
                if ent is None and code == "VAULT_NOT_FOUND" and not did_force_discover:
                    did_force_discover = True
                    if self._maybe_autodiscover_remotes(force=True):
                        entries, reg_warn = self.registry.reload_if_needed()
                        ent, cands, code = self._resolve_explicit_vault(str(rv), entries)
                if ent is None:
                    return {
                        "error": f"Cannot resolve vault '{rv}' ({code})",
                        "code": code,
                        **({"candidates": cands} if cands else {}),
                    }
                if ent.vault_id not in seen_vids:
                    seen_vids.add(ent.vault_id)
                    chosen_entries.append((ent, 1.0))
        else:
            disc = self.tool_discover({"query": question, "include_sensitive": False, "limit": 10})
            candidates = [
                v for v in disc.get("vaults") or ()
                if v.get("status") not in {"offline", "blocked"} and not v.get("acl_restricted")
            ]
            top_score = float(candidates[0]["score"]) if candidates else 0.0
            if not candidates or top_score < AUTO_ROUTE_TAU_MIN:
                return {
                    "route_status": "needs_selection",
                    "message": "No vault matched confidently for auto-routing; specify `vaults` explicitly.",
                    "candidates": candidates[:5],
                    "isolated_vaults_count": disc.get("isolated_vaults_count", 0),
                }
            for cand in candidates:
                sc = float(cand["score"])
                if sc >= AUTO_ROUTE_TAU_MIN and sc >= (AUTO_ROUTE_TOP_RATIO * top_score):
                    ent = entries.get(cand["id"])
                    if ent is not None:
                        chosen_entries.append((ent, sc))
                if len(chosen_entries) >= MAX_CONTEXT_VAULTS:
                    break

        pool_metas: list[dict[str, Any]] = []
        guard_error: dict[str, Any] | None = None
        for ent, sc in chosen_entries:
            cfg, v_egress, is_sens, blk_code, blk_msg = self._entry_security_meta(ent)
            if blk_code == "POLICY_UNAVAILABLE":
                return {"error": blk_msg, "code": blk_code, "vault": ent.vault_id}
            if blk_code == "SENSITIVE_GUARD_REQUIRED" and guard_error is None:
                guard_error = {"error": blk_msg, "code": blk_code, "vault": ent.vault_id}
            pool_metas.append({
                "id": ent.vault_id,
                "name": (cfg.name if cfg is not None else ent.name) or ent.vault_id,
                "kind": ent.kind,
                "sensitive": is_sens,
                "vault_llm_egress": v_egress,
                "score": sc,
                "entry": ent,
            })

        ok_pool, pool_code, eff_egress, force_omit = self._validate_pool_mutex(pool_metas)
        if not ok_pool:
            return {
                "error": eff_egress,
                "code": pool_code,
                "llm_egress": "only_local",
                "force_omit_query": True,
                "sensitive": True,
                "omit_query": True,
            }
        if guard_error is not None:
            return guard_error

        raw_budget = args.get("max_tokens")
        total_budget = max(1000, min(int(raw_budget) if isinstance(raw_budget, int) and not isinstance(raw_budget, bool) else 4800, 8000))
        k = len(pool_metas)
        if k == 1:
            budgets = [total_budget]
        else:
            floor = 800
            rem = max(0, total_budget - floor * k)
            score_sum = sum(max(0.1, float(m["score"])) for m in pool_metas) or float(k)
            budgets = [
                min(total_budget, 2800, floor + int(rem * (max(0.1, float(m["score"])) / score_sum)))
                for m in pool_metas
            ]

        omit_query = bool(args.get("omit_query")) or force_omit

        def _query_one(meta: dict[str, Any], budget: int) -> dict[str, Any]:
            if cancel_token is not None and cancel_token.is_cancelled:
                return {"vault_id": meta["id"], "error": "CANCELLED", "code": "CANCELLED"}
            ent: VaultRegistryEntry = meta["entry"]
            if ent.kind == "remote":
                if self._remote_client is None:
                    return {"vault_id": ent.vault_id, "error": "Remote federation not configured", "code": "REMOTE_UNAVAILABLE"}
                try:
                    r_res = self._remote_client.context(
                        ent,
                        {
                            "question": question,
                            "focus_terms": args.get("focus_terms"),
                            "expanded_terms": args.get("expanded_terms"),
                            "max_tokens": budget,
                            "expand_hops": args.get("expand_hops") or 0,
                            "omit_query": omit_query,
                            "errata_only": True,
                        },
                        cancel_token=cancel_token,
                    )
                    return {"vault_id": ent.vault_id, "vault_name": meta["name"], "res": r_res}
                except Exception as exc:
                    err_s = "REDACTED:REMOTE_ERROR" if omit_query else apply_secret_scrub(str(exc))
                    return {"vault_id": ent.vault_id, "error": err_s, "code": "REMOTE_ERROR"}

            handle, principal, _pmeta, err_code, err_msg = self._acquire_local_handle(ent)
            if handle is None or principal is None:
                return {"vault_id": ent.vault_id, "error": err_msg if not omit_query else f"REDACTED:{err_code}", "code": err_code}
            try:
                res = handle.service.tool_context(
                    {
                        "question": question,
                        "focus_terms": args.get("focus_terms"),
                        "expanded_terms": args.get("expanded_terms"),
                        "max_tokens": budget,
                        "expand_hops": args.get("expand_hops") or 0,
                        "omit_query": omit_query,
                    },
                    principal=principal,
                )
                return {"vault_id": ent.vault_id, "vault_name": meta["name"], "res": res}
            finally:
                handle.release()

        futures = [self._executor.submit(_query_one, m, b) for m, b in zip(pool_metas, budgets)]
        results: list[dict[str, Any]] = []
        for fut in as_completed(futures):
            results.append(fut.result())

        # Preserve request order
        order = {m["id"]: idx for idx, m in enumerate(pool_metas)}
        results.sort(key=lambda r: order.get(r["vault_id"], 99))

        md_parts: list[str] = []
        wiki_hits: list[dict[str, Any]] = []
        primary_hits: list[dict[str, Any]] = []
        missing_concepts: list[str] = []
        boundary_notes: list[str] = []
        bridge_hints: list[str] = []
        partial_errors: dict[str, str] = {}
        errata_pin_count = 0

        for item in results:
            vid = item["vault_id"]
            if "error" in item:
                partial_errors[vid] = str(item["error"])
                continue
            r = item["res"]
            if isinstance(r, dict) and "error" in r:
                partial_errors[vid] = str(r["error"])
                continue
            if not isinstance(r, dict):
                continue
            vname = item.get("vault_name") or vid
            chunk_md = str(r.get("context_markdown") or "").strip()
            if chunk_md:
                md_parts.append(f"<!-- vault: {vid} ({vname}) -->\n{chunk_md}" if k > 1 else chunk_md)
            for wh in r.get("wiki_hits") or ():
                if isinstance(wh, dict):
                    wiki_hits.append({**wh, "vault": vid})
            for ph in r.get("primary_hits") or ():
                if isinstance(ph, dict):
                    primary_hits.append({**ph, "vault": vid})
            for mc in r.get("missing_concepts") or ():
                if mc not in missing_concepts:
                    missing_concepts.append(mc)
            for bn in r.get("boundary_notes") or ():
                clean_bn = _scrub_boundary_note_concepts(bn) if omit_query else bn
                if clean_bn not in boundary_notes:
                    boundary_notes.append(clean_bn)
            for bh in r.get("bridge_hints") or ():
                if bh not in bridge_hints:
                    bridge_hints.append(bh)
            errata_pin_count += int(r.get("errata_pin_count") or 0)

        out: dict[str, Any] = {
            "route_status": "ok",
            "vaults": [m["id"] for m in pool_metas],
            "context_markdown": "\n\n---\n\n".join(md_parts),
            "wiki_hits": wiki_hits,
            "primary_hits": primary_hits,
            "missing_concepts": missing_concepts,
            "boundary_notes": boundary_notes,
            "bridge_hints": bridge_hints,
            "errata_pin_count": errata_pin_count,
            "memory_count": errata_pin_count,
            "llm_egress": eff_egress,
            "force_omit_query": force_omit,
            "omit_query": omit_query,
            "sensitive": any(m["sensitive"] for m in pool_metas),
            "partial_error": bool(partial_errors),
            "partial_errors": partial_errors,
        }
        if reg_warn:
            out["registry_warning"] = reg_warn
        return out

    def _dispatch_single_local_tool(
        self,
        args: dict[str, Any],
        fn: Callable[[KBService, dict[str, Any], Principal], Any],
        *,
        remote_op: str = "",
        cancel_token: CancelToken | None = None,
    ) -> tuple[Any, bool]:
        clean = dict(args or {})
        clean.pop("user", None)
        clean.pop("groups", None)
        vid = str(clean.pop("vault", "") or "").strip()
        if not vid:
            return {"error": "vault is required"}, True
        entries, _ = self.registry.reload_if_needed()
        ent, cands, code = self._resolve_explicit_vault(vid, entries)
        if ent is None and code == "VAULT_NOT_FOUND":
            if self._maybe_autodiscover_remotes(force=True):
                entries, _ = self.registry.reload_if_needed()
                ent, cands, code = self._resolve_explicit_vault(vid, entries)
        if ent is None:
            return {"error": f"Cannot resolve vault '{vid}' ({code})", "code": code, **({"candidates": cands} if cands else {})}, True
        if ent.kind == "remote":
            if self._remote_client is None or not remote_op:
                return {"error": "Remote federation not configured", "code": "REMOTE_UNAVAILABLE"}, True
            omit_q = bool(clean.get("omit_query")) or ent.sensitive or (ent.vault_llm_egress in _RESTRICTED_EGRESS)
            if omit_q:
                clean["omit_query"] = True
            try:
                fn_rem = getattr(self._remote_client, remote_op)
                res = fn_rem(ent, clean, cancel_token=cancel_token)
            except Exception as exc:
                err_s = "REDACTED:REMOTE_ERROR" if omit_q else apply_secret_scrub(str(exc))
                return {"error": err_s, "code": "REMOTE_ERROR"}, True
            if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], bool):
                return res
            is_err = isinstance(res, dict) and "error" in res
            if is_err and omit_q and isinstance(res, dict):
                rc = str(res.get("code") or "REMOTE_ERROR")
                return {"error": f"REDACTED:{rc}", "code": rc}, True
            return res, is_err
        handle, principal, _pmeta, err_code, err_msg = self._acquire_local_handle(ent)
        if handle is None or principal is None:
            return {"error": err_msg, "code": err_code}, True
        try:
            res = fn(handle.service, clean, principal)
            if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], bool):
                return res
            return res, isinstance(res, dict) and "error" in res
        finally:
            handle.release()

    def tool_search(self, args: dict[str, Any], *, cancel_token: CancelToken | None = None) -> tuple[dict[str, Any], bool]:
        return self._dispatch_single_local_tool(
            args,
            lambda svc, a, p: svc.tool_search(a, principal=p),
            remote_op="search",
            cancel_token=cancel_token,
        )

    def tool_read(self, args: dict[str, Any], *, cancel_token: CancelToken | None = None) -> tuple[dict[str, Any], bool]:
        return self._dispatch_single_local_tool(
            args,
            lambda svc, a, p: svc.tool_read(a, principal=p),
            remote_op="read",
            cancel_token=cancel_token,
        )

    def tool_list(self, args: dict[str, Any], *, cancel_token: CancelToken | None = None) -> tuple[dict[str, Any], bool]:
        return self._dispatch_single_local_tool(
            args,
            lambda svc, a, p: svc.tool_list(a, principal=p),
            remote_op="list",
            cancel_token=cancel_token,
        )

    def tool_inspect_visual(
        self,
        args: dict[str, Any],
        *,
        cancel_token: CancelToken | None = None,
    ) -> tuple[list[dict[str, Any]] | dict[str, Any], bool]:
        return self._dispatch_single_local_tool(
            args,
            lambda svc, a, p: svc.tool_inspect_visual(a, principal=p),
            remote_op="inspect_visual",
            cancel_token=cancel_token,
        )

    def tool_status(self, args: dict[str, Any]) -> dict[str, Any]:
        entries, reg_warn = self.registry.reload_if_needed()
        vid = str((args or {}).get("vault") or "").strip()
        if not vid:
            with self._handle_lock:
                loaded_ids = list(self._handles.keys())
                retired_cnt = len(self._retired)
                blocked_map = {k: v[1] for k, v in self._policy_blocks.items()}
            bstats = self.sqlite_budget.stats()
            return {
                "server": "wiki-kb",
                "version": __version__,
                "registered_vaults": len(entries),
                "loaded_vaults": loaded_ids,
                "max_loaded_vaults": self.max_loaded_vaults,
                "retired_handles": retired_cnt,
                "policy_blocks": blocked_map,
                "sqlite_budget": bstats,
                "estimated_fd_ceiling": bstats["total_budget"] + bstats["remote_socket_cap"] + bstats["errata_open_cap"] + 24,
                **({"registry_warning": reg_warn} if reg_warn else {}),
            }
        ent, cands, code = self._resolve_explicit_vault(vid, entries)
        if ent is None:
            return {"error": f"Cannot resolve vault '{vid}' ({code})", "code": code, **({"candidates": cands} if cands else {})}
        if ent.kind == "remote":
            live_meta = None
            probe_err = ""
            if self._remote_client is not None and hasattr(self._remote_client, "probe_vault"):
                try:
                    live_meta = self._remote_client.probe_vault(ent)
                except Exception as exc:
                    probe_err = apply_secret_scrub(str(exc))
            if isinstance(live_meta, dict):
                return {
                    "id": ent.vault_id,
                    "name": str(live_meta.get("name") or ent.name),
                    "kind": "remote",
                    "status": "online",
                    "generation_id": str(live_meta.get("generation_id") or ""),
                    "docs": int(live_meta.get("docs") or 0),
                    "sections": int(live_meta.get("sections") or 0),
                    "sensitive": bool(live_meta.get("sensitive") is True),
                    "vault_llm_egress": str(live_meta.get("vault_llm_egress") or live_meta.get("llm_egress") or "undeclared"),
                    "llm_egress": str(live_meta.get("llm_egress") or "undeclared"),
                    "cached_supports_search": bool(live_meta.get("supports_search", True)),
                }
            return {
                "id": ent.vault_id,
                "name": ent.name,
                "kind": "remote",
                "status": "offline" if probe_err else ent.status,
                "vault_llm_egress": ent.vault_llm_egress or "undeclared",
                "cached_supports_search": ent.cached_supports_search,
                **({"probe_error": probe_err} if probe_err else {}),
            }
        handle, principal, pmeta, err_code, err_msg = self._acquire_local_handle(ent)
        if handle is None or principal is None:
            return {
                "id": ent.vault_id,
                "name": ent.name,
                "kind": "local",
                "policy_error": err_code,
                "error": err_msg,
                "acl_restricted": bool(pmeta.get("acl_restricted")),
                "errata_count": 0,
            }
        try:
            snap = handle.service._snapshot
            errata_cnt = self.errata_reader.count_active_errata(
                handle.cfg,
                policy=handle.policy,
                principal=principal,
            )
            return {
                "id": ent.vault_id,
                "name": handle.cfg.name,
                "kind": "local",
                "generation_id": snap.generation_id if snap is not None else "",
                "ready": snap is not None,
                "index_warning": handle.index_warning,
                "acl_restricted": bool(pmeta.get("acl_restricted")),
                "sensitive": is_private_vault(handle.cfg, vault_id=ent.vault_id, config_dir=self.config_dir),
                "vault_llm_egress": resolve_vault_llm_egress(
                    handle.cfg.llm_egress,
                    vault_sensitive=is_private_vault(handle.cfg, vault_id=ent.vault_id, config_dir=self.config_dir),
                ),
                "errata_count": errata_cnt,
            }
        finally:
            handle.release()

    def dispatch_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None,
        *,
        cancel_token: CancelToken | None = None,
    ) -> tuple[list[dict[str, Any]] | str, bool]:
        if name not in _HUB_TOOL_NAMES:
            return json.dumps({"error": f"Unknown or forbidden tool on wiki-kb: {name}"}, ensure_ascii=False), True
        args = dict(arguments) if isinstance(arguments, dict) else {}
        if name == "kb_discover":
            out = self.tool_discover(args)
            return json.dumps(out, ensure_ascii=False), "error" in out
        if name == "kb_context":
            out = self.tool_context(args, cancel_token=cancel_token)
            return json.dumps(out, ensure_ascii=False), "error" in out
        if name == "kb_search":
            res, is_err = self.tool_search(args, cancel_token=cancel_token)
            return json.dumps(res, ensure_ascii=False), is_err
        if name == "kb_read":
            res, is_err = self.tool_read(args, cancel_token=cancel_token)
            return json.dumps(res, ensure_ascii=False), is_err
        if name == "kb_list":
            res, is_err = self.tool_list(args, cancel_token=cancel_token)
            return json.dumps(res, ensure_ascii=False), is_err
        if name == "kb_inspect_visual":
            res, is_err = self.tool_inspect_visual(args, cancel_token=cancel_token)
            if isinstance(res, list):
                return res, is_err
            return json.dumps(res, ensure_ascii=False), is_err
        out = self.tool_status(args)
        return json.dumps(out, ensure_ascii=False), "error" in out

    def handle_jsonrpc_message(
        self,
        msg: dict[str, Any],
        *,
        cancel_token: CancelToken | None = None,
    ) -> dict[str, Any] | None:
        method = msg.get("method")
        req_id = msg.get("id")
        is_notif = "id" not in msg

        if method == "initialize":
            params = msg.get("params") or {}
            client_proto = str(params.get("protocolVersion") or "")
            proto = client_proto if client_proto in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "wiki-kb", "version": __version__},
                    "instructions": self.build_server_instructions(),
                },
            }
        if method in {"notifications/initialized", "notifications/cancelled"} or is_notif:
            return None
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": HUB_TOOLS_SPEC}}
        if method == "tools/call":
            params = msg.get("params") or {}
            tname = str(params.get("name") or "")
            targs = params.get("arguments")
            payload, is_err = self.dispatch_tool(tname, targs, cancel_token=cancel_token)
            content = payload if isinstance(payload, list) else [{"type": "text", "text": payload}]
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": content, "isError": is_err},
            }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def run_hub_stdio(*, config_dir: Path | str | None = None) -> int:
    """Run the `wiki-kb` unified read-only MCP server over UTF-8 newline-delimited stdio."""
    write_lock = threading.Lock()
    active_tokens_lock = threading.Lock()
    active_tokens: dict[Any, CancelToken] = {}

    def _emit(obj: dict[str, Any]) -> None:
        raw = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8", errors="replace")
        with write_lock:
            buf = getattr(sys.stdout, "buffer", None)
            if buf is not None:
                buf.write(raw)
                buf.flush()
            else:
                sys.stdout.write(raw.decode("utf-8", errors="replace"))
                sys.stdout.flush()

    svc = KBHubService(config_dir=config_dir)
    pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="wctx-hub-rpc")

    def _run_msg(msg: dict[str, Any]) -> None:
        req_id = msg.get("id")
        tok = CancelToken() if "id" in msg else None
        if tok is not None:
            with active_tokens_lock:
                active_tokens[req_id] = tok
        try:
            resp = svc.handle_jsonrpc_message(msg, cancel_token=tok)
            if resp is not None:
                _emit(resp)
        except Exception as exc:
            if "id" in msg:
                _emit({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": apply_secret_scrub(str(exc))},
                })
        finally:
            if tok is not None:
                with active_tokens_lock:
                    active_tokens.pop(req_id, None)

    try:
        while True:
            raw_line = sys.stdin.buffer.readline(MAX_STDIN_BYTES + 1)
            if not raw_line:
                break
            if len(raw_line) > MAX_STDIN_BYTES:
                _emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Request too large"}})
                continue
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError as exc:
                _emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}})
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("method") == "notifications/cancelled":
                params = msg.get("params") or {}
                cid = params.get("requestId")
                with active_tokens_lock:
                    ctok = active_tokens.get(cid)
                if ctok is not None:
                    ctok.cancel("cancelled")
                continue
            if msg.get("method") == "tools/call":
                pool.submit(_run_msg, msg)
            else:
                _run_msg(msg)
    finally:
        with active_tokens_lock:
            for ctok in active_tokens.values():
                ctok.cancel("eof")
        pool.shutdown(wait=False, cancel_futures=True)
        svc.close()
    return 0
