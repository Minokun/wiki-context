"""Unified Agent & Operational Memory Engine (`MemoryEngine` + Vault `MemoryStore`).

Architecture:
- Store of Record: Human-readable Markdown files with YAML frontmatter v2
  - Global/Project/Agent memory: `<WCTX_HOME or ~/.wiki-context>/memory/{global,projects,agents}/` + `CORE.md`
  - Vault operational memory & errata: `<vault>/notes/` (`--layout en`) or `<vault>/记忆/` (`--layout zh`)
- Search Index: Derived WAL-mode SQLite FTS5 (`<root>/.index/memory.sqlite`), zero external
  dependencies, `<5 ms` incremental upsert, and 100% rebuildable from Markdown files.
- High Recall Without Embeddings:
  1. Core Memory always-on retrieval (`profile` / `preference` / `rule` / `pinned=True`);
  2. Write-time `triggers` ("举一反三" colloquial aliases & scenarios) weighted 2.2x in FTS5;
  3. Bilingual code-preserving tokenization (`search.tokenize` / `search.tokenize_query`) + multi-signal ranking;
  4. Zero-LLM write-time deduplication, `similar_existing` conflict hints, and `supersedes` state machine.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import threading
from collections import OrderedDict
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from .config import VaultConfig
from .freshness import parse_wiki_frontmatter, split_frontmatter
from .memory_temporal import (
    coerce_occurred_iso,
    extract_query_temporal_span,
    is_date_only_str,
    merge_occurred_spans,
    note_event_span,
    note_has_explicit_occurred,
    parse_temporal_bound,
    spans_overlap,
    strip_query_temporal_span,
)
from .search import encode_fts_token, tokenize, tokenize_query
from .state_lock import atomic_write_text, file_lock, replace_with_retry
from .telemetry import apply_secret_scrub
from .time_utils import (
    iso_shanghai,
    now_shanghai,
    parse_iso_epoch,
    parse_iso_shanghai,
    slug_shanghai,
    to_shanghai_iso,
    today_shanghai,
)

MEMORY_SCHEMA_VERSION = 1

TRUST_TIER_UNTRUSTED = 0
TRUST_TIER_OBSERVED = 1
TRUST_TIER_CONFIRMED = 2
VALID_TRUST_TIERS = frozenset({TRUST_TIER_UNTRUSTED, TRUST_TIER_OBSERVED, TRUST_TIER_CONFIRMED})

_SYSTEM_MARKDOWN_FILES = frozenset({"CORE.md", "PORTRAIT.md"})

MAX_PROOF_REFS = 16
MAX_EVOLUTION_ENTRIES = 2
MAX_EVOLUTION_ENTRY_CHARS = 160

_PROMOTED_V1_EXTRA_KEYS = frozenset({
    "proof_count",
    "proof_refs",
    "evolution",
    "occurred_start",
    "occurred_end",
})

_STANDARD_FRONTMATTER_KEYS = frozenset({
    "id", "kind", "scope", "project", "agent", "status", "pinned", "importance",
    "trust_tier", "author", "created_at", "updated_at", "valid_from", "valid_until",
    "expires_at", "supersedes", "superseded_by", "consolidated_into", "why",
    "triggers", "entities", "tags", "related_sources", "rejected_options",
}) | _PROMOTED_V1_EXTRA_KEYS

VALID_MEMORY_KINDS = frozenset({
    "profile",
    "preference",
    "rule",
    "reference",
    "fact",
    "procedure",
    "episode",
    "errata",
    # Backward-compatible v1 vault kinds
    "insight",
    "decision",
    "glossary",
})

CANONICAL_KIND_MAP: dict[str, str] = {
    "insight": "fact",
    "decision": "episode",
    "glossary": "reference",
}

VALID_MEMORY_STATUSES = frozenset({"active", "superseded", "consolidated", "archived"})
VALID_MEMORY_SCOPES = frozenset({"global", "project", "agent", "vault"})

DEFAULT_PROJECT_DORMANT_DAYS = 90
VALID_PROJECT_STATUSES = frozenset({"active", "dormant", "archived"})
VALID_CONFLICT_DECISIONS = frozenset({"replace", "coexist", "discard_new"})
DECAY_FLOOR_DEFAULT = 0.15
DEFAULT_RECALL_MIN_SCORE = 0.04

_ENV_QUALIFIER_PATTERNS: dict[str, re.Pattern[str]] = {
    "dev": re.compile(r"(?:开发环境|本地开发|本地环境|\bdev\b|\bdevelopment\b|\blocalhost\b)", re.I),
    "test": re.compile(r"(?:测试环境|预发(?:环境)?|\btest\b|\bstaging\b|\bqa\b|\buat\b)", re.I),
    "prod": re.compile(r"(?:生产环境|线上环境|正式环境|\bprod\b|\bproduction\b)", re.I),
}
_UPDATE_SIGNAL_RE = re.compile(
    r"(?:已迁移[到至]|迁移[到至]|已改[为成]|改[为成]|换[成作]|替换为|替换成|改用|不再使用|不再用|"
    r"已废弃|废弃|已弃用|弃用|已下线|下线|升级[到至为]|切换[到至为]|"
    r"\bswitched\s+to\b|\bmigrated\s+to\b|\bno\s+longer\s+use\b|\bdeprecated\b|"
    r"\bmoved\s+from\b|\binstead\s+of\b|\breplaced\s+.{1,30}\s+with\b|\bchanged\s+.{1,30}\s+to\b)",
    re.I,
)
_PORT_SLOT_RE = re.compile(
    r"(?:(?:端口|port)\s*(?:为|是|改为|设为|监听|=|is|to|:|：)?\s*|(?<=[\da-zA-Z\]])\:)\s*(\d{2,5})\b|"
    r"\b(\d{2,5})\s*(?:号)?端口",
    re.I,
)
_VERSION_SLOT_RE = re.compile(
    r"\b(?:v|python\s*|node\s*|postgres(?:ql)?\s*|redis\s*|mysql\s*|react\s*|vue\s*|django\s*|fastapi\s*|go\s*|rust\s*)(\d+(?:\.\d+)*)\b",
    re.I,
)
_IP_SLOT_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_RESTRICT_RULE_RE = re.compile(
    r"(?:必须|务必|禁止|严禁|不得|不要|不可|强制|启用|开启|\balways\b|\bmust\b|\bnever\b|\bforbid|\bprohibit|\bdo\s+not\b|\bdon't\b|\benable[sd]?\b)",
    re.I,
)
_RELAX_RULE_RE = re.compile(
    r"(?:可以跳过|允许跳过|允许|无需|不必|不强制|取消|不再强制|禁用|停用|关闭|可选|\boptional\b|\ballow\b|\bdisable[sd]?\b)",
    re.I,
)

_GENERIC_PROJECT_NAMES = frozenset({
    "app", "src", "web", "api", "doc", "docs", "test", "tests", "tmp",
    "dev", "prod", "main", "home", "work", "code", "repo", "data",
    "tool", "tools", "project", "projects", "desktop", "workspace",
})
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")

CORE_MEMORY_KINDS = frozenset({"profile", "preference", "rule"})

DEFAULT_IMPORTANCE_BY_KIND: dict[str, float] = {
    "rule": 0.95,
    "errata": 0.95,
    "profile": 0.90,
    "preference": 0.90,
    "procedure": 0.80,
    "fact": 0.70,
    "insight": 0.70,
    "reference": 0.70,
    "glossary": 0.70,
    "episode": 0.55,
    "decision": 0.55,
}

HALF_LIFE_DAYS_BY_KIND: dict[str, float] = {
    "profile": 0.0,
    "preference": 0.0,
    "rule": 0.0,
    "errata": 0.0,
    "fact": 365.0,
    "insight": 365.0,
    "reference": 365.0,
    "glossary": 365.0,
    "procedure": 365.0,
    "episode": 60.0,
    "decision": 60.0,
}

_NON_PROJECT_ABS_PATHS = frozenset({
    "/",
    "/tmp",
    "/private/tmp",
    "/var",
    "/var/tmp",
    "/Users",
    "/home",
})


def _utc_now() -> dt.datetime:
    return now_shanghai()


def _iso_utc(ts: dt.datetime | None = None) -> str:
    return iso_shanghai(ts)


def _parse_iso_utc(raw: str) -> dt.datetime | None:
    return parse_iso_shanghai(raw)


def _canonical_kind(kind: str) -> str:
    k = (kind or "fact").strip().lower()
    return CANONICAL_KIND_MAP.get(k, k)


def _clamp_importance(val: Any, *, default: float = 0.7) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return default
    return max(0.1, min(1.0, round(f, 3)))


def _normalize_trust_tier(raw: Any, *, default: int = TRUST_TIER_CONFIRMED) -> int:
    if raw is None or raw == "":
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        s = str(raw).strip().lower()
        mapping = {
            "external_untrusted": TRUST_TIER_UNTRUSTED,
            "untrusted": TRUST_TIER_UNTRUSTED,
            "pending": TRUST_TIER_UNTRUSTED,
            "session_observed": TRUST_TIER_OBSERVED,
            "observed": TRUST_TIER_OBSERVED,
            "user_explicit": TRUST_TIER_CONFIRMED,
            "confirmed": TRUST_TIER_CONFIRMED,
        }
        return mapping.get(s, default)
    return max(TRUST_TIER_UNTRUSTED, min(TRUST_TIER_CONFIRMED, val))


def _default_memory_scrub(text: str) -> str:
    if not text:
        return ""
    return str(text)


def load_privacy_policy(
    config_dir: Path | str | None = None,
    memory_root: Path | str | None = None,
    *,
    strict: bool = False,
) -> dict[str, Any]:
    """Load privacy settings from ``console.json`` and ``incognito.json``."""
    cfg_dir = (
        Path(config_dir).expanduser().resolve()
        if config_dir is not None
        else Path(os.environ.get("WCTX_HOME") or (Path.home() / ".wiki-context")).expanduser().resolve()
    )
    mem_dir = (
        Path(memory_root).expanduser().resolve()
        if memory_root is not None
        else (cfg_dir / "memory")
    )
    private_projects: list[str] = []
    private_vaults: list[str] = []

    console_p = cfg_dir / "console.json"
    if console_p.is_file():
        try:
            data = json.loads(console_p.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("console.json root must be an object")
            raw_pp = data.get("private_projects")
            if isinstance(raw_pp, list):
                private_projects = [str(x).strip() for x in raw_pp if str(x).strip()]
            raw_pv = data.get("private_vaults")
            if isinstance(raw_pv, list):
                private_vaults = [str(x).strip() for x in raw_pv if str(x).strip()]
        except (OSError, ValueError) as exc:
            if strict:
                raise ValueError(f"Corrupt or unreadable console.json: {exc}") from exc

    incognito_active = False
    incognito_expires_at = ""
    incognito_p = mem_dir / "incognito.json"
    if incognito_p.is_file():
        try:
            inc = json.loads(incognito_p.read_text(encoding="utf-8"))
            if isinstance(inc, dict) and bool(inc.get("enabled", True)):
                exp_s = str(inc.get("expires_at") or "").strip()
                if not exp_s:
                    incognito_active = True
                else:
                    exp_dt = _parse_iso_utc(exp_s)
                    if exp_dt is not None and exp_dt > _utc_now():
                        incognito_active = True
                        incognito_expires_at = to_shanghai_iso(exp_s)
        except (OSError, ValueError):
            pass

    return {
        "private_projects": private_projects,
        "private_vaults": private_vaults,
        "incognito_active": incognito_active,
        "incognito_expires_at": incognito_expires_at,
    }


def is_incognito_active(memory_root: Path | str | None = None) -> bool:
    return bool(load_privacy_policy(memory_root=memory_root).get("incognito_active"))


def is_project_private(
    project_key: str,
    *,
    config_dir: Path | str | None = None,
    project_path: str = "",
) -> bool:
    pol = load_privacy_policy(config_dir=config_dir)
    blocked = [p.strip().lower() for p in pol.get("private_projects", ()) if p.strip()]
    if not blocked:
        return False
    candidates = {s.strip().lower() for s in (project_key, project_path) if s and s.strip()}
    for cand in candidates:
        for rule in blocked:
            if cand == rule or cand.endswith(f"/{rule}") or cand.startswith(f"{rule}/"):
                return True
    return False


def is_vault_private(
    vault_id: str,
    *,
    config_dir: Path | str | None = None,
    vault_path: str = "",
    fail_closed: bool = False,
) -> bool:
    try:
        pol = load_privacy_policy(config_dir=config_dir, strict=fail_closed)
    except (OSError, ValueError):
        return True if fail_closed else False
    blocked = {v.strip().lower() for v in pol.get("private_vaults", ()) if v.strip()}
    if not blocked:
        return False
    return (vault_id.strip().lower() in blocked) or (bool(vault_path) and vault_path.strip().lower() in blocked)


def _clean_str_list(items: Sequence[Any] | None, *, limit: int = 16, tag_mode: bool = False) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in (items or ()):
        s = str(raw or "").strip()
        if not s:
            continue
        if tag_mode:
            s = re.sub(r"[^\w\u4e00-\u9fff._:/-]+", "-", s).strip("-")
            if not s:
                continue
        s = s[:120]
        low = s.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(s)
        if len(out) >= limit:
            break
    return out


def _safe_slug(raw: str, *, fallback: str = "item") -> str:
    slug = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff._-]+", "-", (raw or "").strip()).strip("-._")
    return slug[:48] or fallback


def _parse_git_remote_url(url: str) -> str:
    u = (url or "").strip()
    if not u:
        return ""
    # SSH form: git@github.com:owner/repo.git
    m_ssh = re.match(r"^(?:[^@]+@)?([^:/]+):(.+?)(?:\.git)?/?$", u)
    if m_ssh and "://" not in u:
        host = m_ssh.group(1).lower()
        path = m_ssh.group(2).strip("/")
        return f"{host}/{path}" if path else ""
    # HTTP/HTTPS/SSH URL form
    m_url = re.match(r"^[a-zA-Z+]+://(?:[^@/]+@)?([^/:]+)(?::\d+)?/(.+?)(?:\.git)?/?$", u)
    if m_url:
        host = m_url.group(1).lower()
        path = m_url.group(2).strip("/")
        return f"{host}/{path}" if path else ""
    return ""


def _read_git_origin_url(repo_root: Path) -> str:
    git_entry = repo_root / ".git"
    cfg_path: Path | None = None
    if git_entry.is_dir():
        cfg_path = git_entry / "config"
    elif git_entry.is_file():
        try:
            first = git_entry.read_text(encoding="utf-8", errors="replace").strip()
            if first.lower().startswith("gitdir:"):
                gd = Path(first.split(":", 1)[1].strip())
                if not gd.is_absolute():
                    gd = (repo_root / gd).resolve()
                cand = gd / "config"
                if not cand.is_file() and (gd.parent.parent / "config").is_file():
                    cand = gd.parent.parent / "config"
                cfg_path = cand
        except OSError:
            return ""
    if cfg_path is None or not cfg_path.is_file():
        return ""
    try:
        raw = cfg_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    in_origin = False
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("["):
            in_origin = s.lower() == '[remote "origin"]'
            continue
        if in_origin and s.lower().startswith("url"):
            if "=" in s:
                return _parse_git_remote_url(s.split("=", 1)[1].strip())
    return ""


def resolve_project_key(path_or_key: str | Path | None = None) -> tuple[str, str, str]:
    """Resolve ``(canonical_key, display_name, source)`` for a workspace or explicit project key.

    Rejects home directory, filesystem root, and ``/tmp`` so desktop/IDE processes launched
    from ``~`` or ``/`` never bind memories to a bogus project.
    """
    home_res = Path.home().expanduser().resolve()

    if path_or_key is not None and not isinstance(path_or_key, Path):
        raw_s = str(path_or_key).strip()
        if not raw_s:
            path_or_key = None
        else:
            is_path_like = (
                raw_s.startswith(("/", "~", "./", "../"))
                or "\\" in raw_s
                or (len(raw_s) >= 2 and raw_s[1] == ":")
                or Path(raw_s).expanduser().exists()
            )
            if not is_path_like:
                disp = raw_s.rsplit("/", 1)[-1] or raw_s
                return raw_s, disp, "explicit"
            target_p = Path(raw_s).expanduser().resolve()
            explicit_mode = True
    else:
        explicit_mode = path_or_key is not None
        target_p = Path(path_or_key).expanduser().resolve() if path_or_key is not None else Path.cwd().resolve()

    if path_or_key is None:
        env_proj = (os.environ.get("WCTX_PROJECT") or "").strip()
        if env_proj:
            return resolve_project_key(env_proj)
        target_p = Path.cwd().resolve()

    target_str = str(target_p)
    if target_p == home_res or target_p == target_p.parent or target_str in _NON_PROJECT_ABS_PATHS:
        return "", "", "none"
    if not target_p.exists() or not target_p.is_dir():
        return "", "", "none"

    cur = target_p
    while True:
        if (cur / ".git").exists():
            origin_key = _read_git_origin_url(cur)
            if origin_key:
                disp = origin_key.rsplit("/", 1)[-1] or cur.name
                return origin_key, disp, ("explicit" if explicit_mode else "git_remote")
            short_h = hashlib.sha256(str(cur).encode("utf-8")).hexdigest()[:8]
            return f"local/{cur.name}--{short_h}", cur.name, ("explicit" if explicit_mode else "cwd")
        if cur == home_res or cur == cur.parent:
            break
        cur = cur.parent

    if explicit_mode:
        short_h = hashlib.sha256(str(target_p).encode("utf-8")).hexdigest()[:8]
        return f"local/{target_p.name}--{short_h}", target_p.name, "explicit"
    return "", "", "none"


def project_dir_name(project_key: str) -> str:
    slug = _safe_slug(project_key.rsplit("/", 1)[-1], fallback="project")
    digest = hashlib.sha256(project_key.encode("utf-8")).hexdigest()[:8]
    return f"{slug}--{digest}"


def resolve_project_local_path(path_or_key: str | Path | None = None) -> str:
    """Resolve an existing local workspace/repo root path, or ``""`` for non-path keys."""
    home_res = Path.home().expanduser().resolve()

    if path_or_key is not None and not isinstance(path_or_key, Path):
        raw_s = str(path_or_key).strip()
        if not raw_s:
            path_or_key = None
        else:
            is_path_like = (
                raw_s.startswith(("/", "~", "./", "../"))
                or "\\" in raw_s
                or (len(raw_s) >= 2 and raw_s[1] == ":")
                or Path(raw_s).expanduser().exists()
            )
            if not is_path_like:
                return ""
            try:
                target_p = Path(raw_s).expanduser().resolve()
            except OSError:
                return ""
            explicit_mode = True
    else:
        explicit_mode = path_or_key is not None
        try:
            target_p = (
                Path(path_or_key).expanduser().resolve()
                if path_or_key is not None
                else Path.cwd().resolve()
            )
        except OSError:
            return ""

    if path_or_key is None:
        env_proj = (os.environ.get("WCTX_PROJECT") or "").strip()
        if env_proj:
            return resolve_project_local_path(env_proj)
        try:
            target_p = Path.cwd().resolve()
        except OSError:
            return ""

    target_str = str(target_p)
    if target_p == home_res or target_p == target_p.parent or target_str in _NON_PROJECT_ABS_PATHS:
        return ""
    if not target_p.exists() or not target_p.is_dir():
        return ""

    cur = target_p
    while True:
        if (cur / ".git").exists():
            return str(cur)
        if cur == home_res or cur == cur.parent:
            break
        cur = cur.parent

    if explicit_mode:
        return str(target_p)
    return ""


def project_display_name(project_key: str) -> str:
    """Extract human-readable project name, stripping trailing ``--<8hex>`` hash suffixes."""
    s = (project_key or "").strip().rstrip("/")
    if not s:
        return ""
    tail = s.rsplit("/", 1)[-1] or s
    cleaned = re.sub(r"--[0-9a-f]{8}$", "", tail)
    return cleaned or tail


def _query_mentions_project(query: str, project_key: str, display_name: str = "") -> bool:
    """Return True when the user explicitly names a project in the query."""
    q_low = (query or "").strip().lower()
    pk_low = (project_key or "").strip().lower()
    if not q_low or not pk_low:
        return False
    if len(pk_low) >= 4 and pk_low in q_low:
        return True

    disp = project_display_name(display_name or pk_low).strip().lower()
    if not disp or disp in _GENERIC_PROJECT_NAMES:
        return False
    if _CJK_CHAR_RE.search(disp):
        return len(disp) >= 2 and disp in q_low
    if len(disp) < 3:
        return False
    return re.search(rf"(?<![a-z0-9_]){re.escape(disp)}(?![a-z0-9_])", q_low) is not None


@dataclass
class MemoryNote:
    note_id: str
    kind: str
    status: str
    author: str
    created_at: str
    related_sources: tuple[str, ...]
    tags: tuple[str, ...]
    text: str
    file_path: Path
    tokens: frozenset[str]
    scope: str = "vault"
    project: str = ""
    agent: str = ""
    pinned: bool = False
    importance: float = 0.7
    updated_at: str = ""
    valid_from: str = ""
    valid_until: str = ""
    expires_at: str = ""
    supersedes: str = ""
    superseded_by: str = ""
    consolidated_into: str = ""
    why: str = ""
    triggers: tuple[str, ...] = ()
    entities: tuple[str, ...] = ()
    access_count: int = 0
    last_accessed_at: str = ""
    trust_tier: int = TRUST_TIER_CONFIRMED
    rejected_options: tuple[str, ...] = ()
    extra_fm: dict[str, Any] = field(default_factory=dict)
    proof_count: int = 1
    proof_refs: tuple[str, ...] = ()
    evolution: tuple[str, ...] = ()
    occurred_start: str = ""
    occurred_end: str = ""

    def to_dict(
        self,
        *,
        score: float | None = None,
        source_vault: str = "",
        project_status: str = "",
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.note_id,
            "note_id": self.note_id,
            "kind": self.kind,
            "scope": self.scope,
            "project": self.project,
            "agent": self.agent,
            "status": self.status,
            "pinned": self.pinned,
            "importance": self.importance,
            "trust_tier": self.trust_tier,
            "author": self.author,
            "created_at": to_shanghai_iso(self.created_at),
            "updated_at": to_shanghai_iso(self.updated_at or self.created_at),
            "valid_from": to_shanghai_iso(self.valid_from),
            "valid_until": to_shanghai_iso(self.valid_until),
            "expires_at": to_shanghai_iso(self.expires_at),
            "supersedes": self.supersedes,
            "superseded_by": self.superseded_by,
            "consolidated_into": self.consolidated_into,
            "why": self.why,
            "triggers": list(self.triggers),
            "entities": list(self.entities),
            "tags": list(self.tags),
            "related_sources": list(self.related_sources),
            "text": self.text,
            "access_count": self.access_count,
        }
        if self.rejected_options:
            out["rejected_options"] = list(self.rejected_options)
        if self.proof_count > 1:
            out["proof_count"] = int(self.proof_count)
        if self.proof_refs:
            out["proof_refs"] = list(self.proof_refs)
        if self.evolution:
            out["evolution"] = list(self.evolution)
        if self.occurred_start:
            # Keep normalized ISO verbatim (preserving .999999+08:00)
            out["occurred_start"] = self.occurred_start
        if self.occurred_end:
            out["occurred_end"] = self.occurred_end
        if self.extra_fm:
            out["extra_fm"] = dict(self.extra_fm)
        if score is not None:
            out["score"] = round(float(score), 4)
        if source_vault:
            out["source_vault"] = source_vault
        if project_status:
            out["project_status"] = project_status
        return out


def _unquote_yaml_scalar(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s.startswith('"') and s.endswith('"'):
        try:
            loaded = json.loads(s)
            if isinstance(loaded, str):
                return loaded
        except ValueError:
            pass
        return s[1:-1]
    if len(s) >= 2 and s.startswith("'") and s.endswith("'"):
        return s[1:-1]
    return s


def _parse_yaml_list_inline(raw: str) -> list[str]:
    s = raw.strip()
    if not s:
        return []
    if s.startswith("[") and s.endswith("]"):
        try:
            loaded = json.loads(s)
            if isinstance(loaded, list):
                return [str(x).strip() for x in loaded if str(x).strip()]
        except ValueError:
            pass
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_unquote_yaml_scalar(x) for x in inner.split(",") if _unquote_yaml_scalar(x)]
    val = _unquote_yaml_scalar(s)
    return [val] if val else []


def _parse_bool(raw: Any, default: bool = False) -> bool:
    if isinstance(raw, bool):
        return raw
    s = str(raw or "").strip().lower()
    if s in {"1", "true", "yes", "on"}:
        return True
    if s in {"0", "false", "no", "off"}:
        return False
    return default


def _env_flag_enabled(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    s = str(raw).strip().lower()
    if s in {"1", "true", "yes", "on"}:
        return True
    if s in {"0", "false", "no", "off"}:
        return False
    return default


def _parse_proof_count(raw: Any, default: int = 1) -> int:
    if isinstance(raw, bool):
        return max(1, min(MAX_PROOF_REFS, int(default)))
    if isinstance(raw, (int, float)):
        try:
            return max(1, min(MAX_PROOF_REFS, int(raw)))
        except (ValueError, OverflowError):
            return max(1, min(MAX_PROOF_REFS, int(default)))
    s = str(raw or "").strip()
    if not s:
        return max(1, min(MAX_PROOF_REFS, int(default)))
    try:
        return max(1, min(MAX_PROOF_REFS, int(s)))
    except ValueError:
        try:
            return max(1, min(MAX_PROOF_REFS, int(float(s))))
        except ValueError:
            return max(1, min(MAX_PROOF_REFS, int(default)))


def _parse_str_tuple(raw: Any, *, limit: int = MAX_PROOF_REFS, max_len: int = 0) -> tuple[str, ...]:
    if raw is None:
        return ()
    items: list[Any]
    if isinstance(raw, (list, tuple)):
        items = list(raw)
    elif isinstance(raw, str):
        s = raw.strip()
        if not s:
            return ()
        if s.startswith("["):
            try:
                loaded = json.loads(s)
                items = list(loaded) if isinstance(loaded, list) else [s]
            except ValueError:
                items = [s]
        else:
            items = [s]
    else:
        return ()
    out: list[str] = []
    for item in items:
        v = str(item or "").strip()
        if not v:
            continue
        if max_len and len(v) > max_len:
            v = v[: max(1, max_len - 1)].rstrip() + "…"
        out.append(v)
        if limit and len(out) >= limit:
            break
    return tuple(out)


def _strip_promoted_extra_keys(extra_fm: dict[str, Any] | None) -> dict[str, Any]:
    if not extra_fm:
        return {}
    return {
        str(k).strip().lower(): v
        for k, v in extra_fm.items()
        if str(k).strip().lower() and str(k).strip().lower() not in _PROMOTED_V1_EXTRA_KEYS
    }


def _build_proof_ref(author: str, *, session_id: str = "", day: str = "") -> str:
    sid = (session_id or "").strip()
    if sid:
        return hashlib.sha256(f"session:{sid}".encode("utf-8")).hexdigest()[:12]
    actor = (author or "agent").strip().lower() or "agent"
    d = (day or today_shanghai()).strip()[:10] or today_shanghai()
    return hashlib.sha256(f"{actor}:{d}".encode("utf-8")).hexdigest()[:12]


def _merge_proof(
    existing_refs: Sequence[str],
    existing_count: int,
    new_ref: str,
    *,
    legacy_seed_ref: str = "",
) -> tuple[tuple[str, ...], int]:
    clean_existing = list(dict.fromkeys(str(r).strip() for r in existing_refs if str(r).strip()))
    base_cnt = max(1, min(MAX_PROOF_REFS, int(existing_count or 1)))
    if not _env_flag_enabled("WCTX_MEMORY_PROOF_COUNT", True):
        return tuple(clean_existing[:MAX_PROOF_REFS]), base_cnt
    if not clean_existing and legacy_seed_ref:
        clean_existing.append(legacy_seed_ref)
    nr = (new_ref or "").strip()
    if nr and nr not in clean_existing and len(clean_existing) < MAX_PROOF_REFS:
        clean_existing.append(nr)
    cnt = min(MAX_PROOF_REFS, max(base_cnt, len(clean_existing)))
    return tuple(clean_existing[:MAX_PROOF_REFS]), cnt


def _append_evolution(
    existing: Sequence[str],
    *,
    old_id: str,
    old_text: str,
    date_iso: str,
    scrub_fn: Callable[[str], str] | None = None,
) -> tuple[str, ...]:
    base = [str(x).strip() for x in existing if str(x).strip()]
    if not _env_flag_enabled("WCTX_MEMORY_EVOLUTION_TRAIL", True):
        return tuple(base[-MAX_EVOLUTION_ENTRIES:])
    scrubber = scrub_fn or (lambda s: s)
    compact = re.sub(r"\s+", " ", scrubber((old_text or "").strip())).strip()
    if not compact:
        return tuple(base[-MAX_EVOLUTION_ENTRIES:])
    day = (date_iso or today_shanghai()).strip()[:10] or today_shanghai()
    entry = f"{day} ← {old_id}: {compact}"
    if len(entry) > MAX_EVOLUTION_ENTRY_CHARS:
        entry = entry[: MAX_EVOLUTION_ENTRY_CHARS - 1].rstrip() + "…"
    if not base or base[-1] != entry:
        base.append(entry)
    return tuple(base[-MAX_EVOLUTION_ENTRIES:])


def _parse_simple_note_frontmatter(fm: str) -> dict[str, Any]:
    list_keys = {"related_sources", "tags", "triggers", "entities", "rejected_options", "proof_refs", "evolution"}
    scalar_keys = {
        "id",
        "kind",
        "scope",
        "project",
        "agent",
        "status",
        "pinned",
        "importance",
        "trust_tier",
        "author",
        "created_at",
        "updated_at",
        "valid_from",
        "valid_until",
        "expires_at",
        "supersedes",
        "superseded_by",
        "consolidated_into",
        "why",
        "proof_count",
        "occurred_start",
        "occurred_end",
    }
    extra_fm: dict[str, Any] = {}
    meta: dict[str, Any] = {
        "id": "",
        "kind": "insight",
        "scope": "",
        "project": "",
        "agent": "",
        "status": "active",
        "pinned": None,
        "importance": None,
        "trust_tier": None,
        "author": "agent",
        "created_at": "",
        "updated_at": "",
        "valid_from": "",
        "valid_until": "",
        "expires_at": "",
        "supersedes": "",
        "superseded_by": "",
        "consolidated_into": "",
        "why": "",
        "proof_count": None,
        "occurred_start": "",
        "occurred_end": "",
        "related_sources": [],
        "tags": [],
        "triggers": [],
        "entities": [],
        "rejected_options": [],
        "proof_refs": [],
        "evolution": [],
        "_extra_fm": extra_fm,
    }
    cur_list: str | None = None
    cur_extra_list: str | None = None
    for raw_ln in fm.splitlines():
        s = raw_ln.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("- "):
            val = _unquote_yaml_scalar(s[2:])
            if cur_list in list_keys:
                if val:
                    meta[cur_list].append(val)
                continue
            if cur_extra_list is not None:
                if val:
                    extra_fm.setdefault(cur_extra_list, []).append(val)
                continue
        if ":" in raw_ln and not raw_ln.startswith((" ", "\t")):
            k, v = raw_ln.split(":", 1)
            key = k.strip().lower()
            cur_list = None
            cur_extra_list = None
            if key in list_keys:
                rest = v.strip()
                if not rest:
                    cur_list = key
                else:
                    meta[key] = _parse_yaml_list_inline(rest)
            elif key in scalar_keys:
                meta[key] = _unquote_yaml_scalar(v)
            elif key:
                rest = v.strip()
                if not rest:
                    extra_fm[key] = []
                    cur_extra_list = key
                elif rest.startswith("[") and rest.endswith("]"):
                    extra_fm[key] = _parse_yaml_list_inline(rest)
                else:
                    extra_fm[key] = _unquote_yaml_scalar(rest)
    return meta


def _yaml_quote(val: str) -> str:
    return json.dumps(str(val or ""), ensure_ascii=False)


def _serialize_note(
    *,
    note_id: str,
    kind: str,
    status: str,
    author: str,
    created_at: str,
    related_sources: Sequence[str],
    tags: Sequence[str],
    text: str,
    scope: str = "vault",
    project: str = "",
    agent: str = "",
    pinned: bool = False,
    importance: float = 0.7,
    trust_tier: int = TRUST_TIER_CONFIRMED,
    extra_fm: dict[str, Any] | None = None,
    updated_at: str = "",
    valid_from: str = "",
    valid_until: str = "",
    expires_at: str = "",
    supersedes: str = "",
    superseded_by: str = "",
    consolidated_into: str = "",
    why: str = "",
    triggers: Sequence[str] = (),
    entities: Sequence[str] = (),
    rejected_options: Sequence[str] = (),
    proof_count: int = 1,
    proof_refs: Sequence[str] = (),
    evolution: Sequence[str] = (),
    occurred_start: str = "",
    occurred_end: str = "",
) -> str:
    lines = [
        "---",
        f"id: {_yaml_quote(note_id)}",
        f"kind: {_yaml_quote(kind)}",
        f"scope: {_yaml_quote(scope)}",
    ]
    if project:
        lines.append(f"project: {_yaml_quote(project)}")
    if agent:
        lines.append(f"agent: {_yaml_quote(agent)}")
    lines.extend([
        f"status: {_yaml_quote(status)}",
        f"pinned: {'true' if pinned else 'false'}",
        f"importance: {round(float(importance), 3)}",
        f"trust_tier: {_normalize_trust_tier(trust_tier)}",
        f"author: {_yaml_quote(author)}",
        f"created_at: {_yaml_quote(created_at)}",
        f"updated_at: {_yaml_quote(updated_at or created_at)}",
    ])
    if valid_from:
        lines.append(f"valid_from: {_yaml_quote(valid_from)}")
    if valid_until:
        lines.append(f"valid_until: {_yaml_quote(valid_until)}")
    if expires_at:
        lines.append(f"expires_at: {_yaml_quote(expires_at)}")
    if supersedes:
        lines.append(f"supersedes: {_yaml_quote(supersedes)}")
    if superseded_by:
        lines.append(f"superseded_by: {_yaml_quote(superseded_by)}")
    if consolidated_into:
        lines.append(f"consolidated_into: {_yaml_quote(consolidated_into)}")
    if why:
        lines.append(f"why: {_yaml_quote(why)}")

    for key, seq in (
        ("triggers", triggers),
        ("entities", entities),
        ("tags", tags),
        ("related_sources", related_sources),
    ):
        if seq:
            lines.append(f"{key}:")
            for item in seq:
                lines.append(f"  - {_yaml_quote(item)}")
        else:
            lines.append(f"{key}: []")

    if rejected_options:
        lines.append("rejected_options:")
        for item in rejected_options:
            lines.append(f"  - {_yaml_quote(item)}")
    p_cnt = _parse_proof_count(proof_count, default=1)
    if p_cnt > 1:
        lines.append(f"proof_count: {p_cnt}")
    if proof_refs:
        lines.append("proof_refs:")
        for item in proof_refs:
            lines.append(f"  - {_yaml_quote(item)}")
    if evolution:
        lines.append("evolution:")
        for item in evolution:
            lines.append(f"  - {_yaml_quote(item)}")
    if occurred_start:
        lines.append(f"occurred_start: {_yaml_quote(occurred_start)}")
    if occurred_end:
        lines.append(f"occurred_end: {_yaml_quote(occurred_end)}")

    if extra_fm:
        for ek in sorted(extra_fm):
            k_clean = str(ek).strip().lower()
            if not k_clean or k_clean in _STANDARD_FRONTMATTER_KEYS:
                continue
            ev = extra_fm[ek]
            if isinstance(ev, (list, tuple)):
                if ev:
                    lines.append(f"{k_clean}:")
                    for item in ev:
                        lines.append(f"  - {_yaml_quote(str(item))}")
                else:
                    lines.append(f"{k_clean}: []")
            else:
                lines.append(f"{k_clean}: {_yaml_quote(str(ev if ev is not None else ''))}")

    lines.append("---")
    lines.append("")
    lines.append(text.strip())
    lines.append("")
    return "\n".join(lines)


def _latest_activity_iso(*timestamps: str) -> str:
    best_ts = ""
    best_ep = -1.0
    for ts in timestamps:
        s = (ts or "").strip()
        if not s:
            continue
        ep = parse_iso_epoch(s)
        if ep > best_ep:
            best_ep = ep
            best_ts = s
    return best_ts


def _recency_decay(
    kind: str,
    ts_iso: str,
    now: dt.datetime,
    *,
    pinned: bool = False,
    floor: float = DECAY_FLOOR_DEFAULT,
) -> float:
    if pinned:
        return 1.0
    hl = HALF_LIFE_DAYS_BY_KIND.get(kind, 365.0)
    if hl <= 0.0:
        return 1.0
    parsed = _parse_iso_utc(ts_iso)
    if parsed is None:
        return 1.0
    age_days = max(0.0, (now - parsed).total_seconds() / 86400.0)
    return max(float(floor), 0.5 ** (age_days / hl))


def _norm_for_dedup(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _extract_env_qualifiers(text: str) -> set[str]:
    found: set[str] = set()
    s = text or ""
    for env_name, pat in _ENV_QUALIFIER_PATTERNS.items():
        if pat.search(s):
            found.add(env_name)
    return found


def _extract_typed_slots(text: str) -> dict[str, set[str]]:
    s = text or ""
    ports: set[str] = set()
    for m in _PORT_SLOT_RE.finditer(s):
        raw_p = (m.group(1) or m.group(2) or "").strip()
        if raw_p.isdigit():
            val = int(raw_p)
            if 1 <= val <= 65535:
                ports.add(raw_p)
    versions = {m.group(1).strip() for m in _VERSION_SLOT_RE.finditer(s) if m.group(1).strip()}
    ips = {m.group(0).strip() for m in _IP_SLOT_RE.finditer(s)}
    return {"port": ports, "version": versions, "ip": ips}


def _classify_memory_relation(
    *,
    new_text: str,
    new_tokens: frozenset[str],
    new_kind: str,
    new_entities: Sequence[str],
    old_note: MemoryNote,
) -> dict[str, Any]:
    """Deterministically classify how a new memory relates to an active existing note."""
    can_new = _canonical_kind(new_kind)
    can_old = _canonical_kind(old_note.kind)
    same_can = can_new == can_old
    inter = len(new_tokens & old_note.tokens)
    union = len(new_tokens | old_note.tokens)
    jaccard = (inter / union) if union > 0 else 0.0
    proj_ignore: set[str] = set()
    if old_note.project:
        for base in (old_note.project.lower(), project_display_name(old_note.project).lower()):
            if base:
                proj_ignore.add(base)
                proj_ignore.add(base.replace("-", "_"))
                proj_ignore.add(base.replace("_", "-"))
                proj_ignore.add(base.replace("-", "").replace("_", ""))
    ent_low = {e.lower() for e in new_entities if e}
    old_ent_low = {e.lower() for e in old_note.entities if e}
    shared_ent = bool((ent_low & old_ent_low) - proj_ignore)
    overlap = (inter / min(len(new_tokens), len(old_note.tokens))) if (new_tokens and old_note.tokens) else 0.0

    new_envs = _extract_env_qualifiers(new_text)
    old_envs = _extract_env_qualifiers(old_note.text)
    if new_envs and old_envs and not (new_envs & old_envs):
        return {
            "relation": "unrelated",
            "confidence": 0.0,
            "reason": "env_disjoint",
            "env_disjoint": True,
        }

    if same_can and _UPDATE_SIGNAL_RE.search(new_text):
        strong_align = jaccard >= 0.22 or (shared_ent and (jaccard >= 0.10 or overlap >= 0.20))
        short_align = jaccard >= 0.10 and overlap >= 0.20 and inter >= 3
        if strong_align or short_align:
            if strong_align:
                conf = 0.90 if ((shared_ent and overlap >= 0.25) or jaccard >= 0.35) else 0.80
            else:
                conf = 0.76
            return {
                "relation": "supersede",
                "confidence": conf,
                "reason": "explicit_update_signal",
                "env_disjoint": False,
            }

    if same_can and (jaccard >= 0.45 or (jaccard >= 0.30 and shared_ent)):
        new_slots = _extract_typed_slots(new_text)
        old_slots = _extract_typed_slots(old_note.text)
        for slot_name in ("port", "version", "ip"):
            if new_slots[slot_name] and old_slots[slot_name] and not (new_slots[slot_name] & old_slots[slot_name]):
                return {
                    "relation": "supersede",
                    "confidence": 0.85,
                    "reason": f"slot_value_changed:{slot_name}",
                    "env_disjoint": False,
                }

    if same_can and can_new in {"rule", "preference"} and jaccard >= 0.35:
        old_res = bool(_RESTRICT_RULE_RE.search(old_note.text))
        old_rel = bool(_RELAX_RULE_RE.search(old_note.text))
        new_res = bool(_RESTRICT_RULE_RE.search(new_text))
        new_rel = bool(_RELAX_RULE_RE.search(new_text))
        if (old_res and not old_rel and new_rel and not new_res) or (old_rel and not old_res and new_res and not new_rel):
            return {
                "relation": "supersede",
                "confidence": 0.82,
                "reason": "rule_polarity_reversed",
                "env_disjoint": False,
            }

    if jaccard >= 0.35 or (same_can and shared_ent and (jaccard >= 0.10 or overlap >= 0.20)):
        conf = round(min(0.70, jaccard + (0.15 if shared_ent else 0.0)), 3)
        return {
            "relation": "conflict",
            "confidence": conf,
            "reason": "similar_topic_overlap",
            "env_disjoint": False,
        }

    return {
        "relation": "unrelated",
        "confidence": 0.0,
        "reason": "",
        "env_disjoint": False,
    }


def _is_expired(expires_at: str, now: dt.datetime) -> bool:
    if not expires_at:
        return False
    dt_exp = _parse_iso_utc(expires_at)
    return bool(dt_exp is not None and dt_exp <= now)


class MemoryCASConflictError(RuntimeError):
    """Raised when a Markdown note changed on disk between read and locked commit."""


def note_file_sha256(path: Path) -> str:
    """Return the lowercase hex SHA-256 digest of a Markdown note's raw bytes."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.bak.tmp")
    try:
        tmp.write_bytes(data)
        replace_with_retry(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class _FileRollbackGuard:
    """Restore snapshotted files and remove newly created files if a multi-file op fails."""

    def __init__(self) -> None:
        self._snapshots: dict[Path, bytes | None] = {}
        self._order: list[Path] = []
        self._committed = False

    def snapshot(self, path: Path) -> None:
        if path in self._snapshots:
            return
        try:
            self._snapshots[path] = path.read_bytes() if path.is_file() else None
        except OSError:
            self._snapshots[path] = None
        self._order.append(path)

    def track_created(self, path: Path) -> None:
        if path in self._snapshots:
            return
        self._snapshots[path] = None
        self._order.append(path)

    def commit(self) -> None:
        self._committed = True

    def rollback(self) -> None:
        if self._committed:
            return
        for path in reversed(self._order):
            raw = self._snapshots.get(path)
            try:
                if raw is None:
                    path.unlink(missing_ok=True)
                else:
                    _atomic_write_bytes(path, raw)
            except OSError:
                pass


class MemoryEngine:
    """Thread-safe, WAL-SQLite FTS5-backed Markdown Memory Engine.

    Supports both:
    - ``flat_layout=True``: Vault-scoped ``<vault>/notes/`` (``记忆/``)
    - ``flat_layout=False``: Global/Project/Agent store under ``~/.wiki-context/memory/``
    """

    def __init__(
        self,
        root_dir: Path | str,
        *,
        flat_layout: bool = False,
        vault_cfg: VaultConfig | None = None,
        scrub_fn: Callable[[str], str] | None = None,
    ):
        self.root_dir = Path(root_dir).expanduser().resolve()
        self.flat_layout = flat_layout
        self.cfg = vault_cfg
        self._scrub = scrub_fn or _default_memory_scrub
        self._lock = threading.Lock()
        self._index_dir = self.root_dir / ".index"
        self._db_path = self._index_dir / "memory.sqlite"
        self._lock_path = self.root_dir / ".memory.lock"
        self._core_path = self.root_dir / "CORE.md"
        self._inbox_dir = self.root_dir / ".inbox"
        self._rejected_path = self._inbox_dir / "rejected.jsonl"
        self._conflicts_path = self.root_dir / ".conflicts.jsonl"
        self._cached_sig: str = ""
        self._notes_by_id: dict[str, MemoryNote] = {}
        self._wiki_refs_cache: dict[str, tuple[int, tuple[str, ...]]] = {}
        self._id_collisions: list[dict[str, str]] = []

    # -- Filesystem scanning & Markdown parsing ----------------------------- #

    def _scan_markdown_entries(self) -> list[tuple[str, str, int, int]]:
        """Fast `os.scandir` scan returning `(rel_posix, abs_path, mtime_ns, size)` in stable order."""
        root_s = str(self.root_dir)
        out: list[tuple[str, str, int, int]] = []

        def _scan_dir(dir_s: str, rel_prefix: str, *, skip_system: bool = False) -> None:
            try:
                with os.scandir(dir_s) as it:
                    batch: list[tuple[str, str, int, int]] = []
                    for entry in it:
                        name = entry.name
                        if not name.endswith(".md"):
                            continue
                        if skip_system and name in _SYSTEM_MARKDOWN_FILES:
                            continue
                        try:
                            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                                continue
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        batch.append((f"{rel_prefix}{name}", entry.path, int(st.st_mtime_ns), int(st.st_size)))
            except OSError:
                return
            if batch:
                batch.sort(key=lambda item: item[0])
                out.extend(batch)

        if not os.path.isdir(root_s):
            return []
        if self.flat_layout:
            _scan_dir(root_s, "", skip_system=True)
            return out

        global_s = os.path.join(root_s, "global")
        if os.path.isdir(global_s) and not os.path.islink(global_s):
            _scan_dir(global_s, "global/")
        for bucket in ("projects", "agents"):
            b_s = os.path.join(root_s, bucket)
            if not (os.path.isdir(b_s) and not os.path.islink(b_s)):
                continue
            try:
                with os.scandir(b_s) as it:
                    children = sorted(
                        (e.name, e.path)
                        for e in it
                        if not e.is_symlink() and e.is_dir(follow_symlinks=False)
                    )
            except OSError:
                continue
            for cname, cpath in children:
                _scan_dir(cpath, f"{bucket}/{cname}/")
        _scan_dir(root_s, "", skip_system=True)
        return out

    def _iter_markdown_files(self) -> list[Path]:
        return [Path(abs_p) for _rel, abs_p, _m, _sz in self._scan_markdown_entries()]

    def _compute_disk_signature(self, *, include_entries: bool = True) -> tuple[str, list[tuple[Path, int]]]:
        scanned = self._scan_markdown_entries()
        if not scanned:
            return "empty", []
        parts = [f"{rel}:{mtime_ns}:{sz}" for rel, _abs_p, mtime_ns, sz in scanned]
        sig = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()
        entries = [(Path(abs_p), mtime_ns) for _rel, abs_p, mtime_ns, _sz in scanned] if include_entries else []
        return sig, entries

    def _parse_markdown_note(self, path: Path) -> MemoryNote | None:
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        fm, body = split_frontmatter(raw)
        meta = _parse_simple_note_frontmatter(fm) if fm else {}
        clean_body = self._scrub(body.strip())
        if not clean_body:
            return None

        kind = str(meta.get("kind") or "insight").strip().lower()
        if kind not in VALID_MEMORY_KINDS:
            kind = "fact"
        status = str(meta.get("status") or "active").strip().lower()
        if status not in VALID_MEMORY_STATUSES:
            status = "active"

        default_scope = "vault" if self.flat_layout else "global"
        raw_scope = str(meta.get("scope") or "").strip().lower()
        if not raw_scope and not self.flat_layout:
            rel_parts = path.relative_to(self.root_dir).parts
            if len(rel_parts) >= 2 and rel_parts[0] == "projects":
                raw_scope = "project"
            elif len(rel_parts) >= 2 and rel_parts[0] == "agents":
                raw_scope = "agent"
        scope = raw_scope if raw_scope in VALID_MEMORY_SCOPES else default_scope

        raw_srcs = meta.get("related_sources") or ()
        if self.cfg is not None:
            norm_srcs = tuple(
                self.cfg.normalize_memory_ref(self._scrub(str(s).strip()))
                for s in raw_srcs
                if str(s).strip()
            )
        else:
            norm_srcs = tuple(self._scrub(str(s).strip()) for s in raw_srcs if str(s).strip())

        triggers_tup = tuple(_clean_str_list([self._scrub(str(x)) for x in (meta.get("triggers") or ())], limit=20))
        entities_tup = tuple(_clean_str_list([self._scrub(str(x)) for x in (meta.get("entities") or ())], limit=16))
        tags_tup = tuple(_clean_str_list([self._scrub(str(x)) for x in (meta.get("tags") or ())], limit=16, tag_mode=True))
        rejected_tup = tuple(_clean_str_list([self._scrub(str(x)) for x in (meta.get("rejected_options") or ())], limit=10))
        why_str = self._scrub(str(meta.get("why") or "").strip())
        trust_tier = _normalize_trust_tier(meta.get("trust_tier"), default=TRUST_TIER_CONFIRMED)
        proj_val = self._scrub(str(meta.get("project") or "").strip())
        agent_val = self._scrub(str(meta.get("agent") or "").strip())
        raw_extra_fm = dict(meta.get("_extra_fm") or {})
        raw_p_cnt = meta.get("proof_count")
        if raw_p_cnt is None or raw_p_cnt == "":
            raw_p_cnt = raw_extra_fm.get("proof_count")
        raw_p_refs = meta.get("proof_refs") or raw_extra_fm.get("proof_refs") or ()
        raw_evo = meta.get("evolution") or raw_extra_fm.get("evolution") or ()
        raw_occ_s = meta.get("occurred_start") or raw_extra_fm.get("occurred_start") or ""
        raw_occ_e = meta.get("occurred_end") or raw_extra_fm.get("occurred_end") or ""
        occ_start_val = coerce_occurred_iso(raw_occ_s, role="start", strict=False)
        occ_end_val = coerce_occurred_iso(raw_occ_e, role="end", strict=False)
        if occ_start_val and occ_end_val:
            try:
                if parse_temporal_bound(occ_end_val, role="end") < parse_temporal_bound(occ_start_val, role="start"):
                    occ_end_val = ""
            except ValueError:
                occ_end_val = ""
        proof_refs_tup = tuple(dict.fromkeys(_parse_str_tuple(raw_p_refs, limit=MAX_PROOF_REFS)))
        proof_count_val = max(_parse_proof_count(raw_p_cnt, default=1), len(proof_refs_tup) or 1)
        proof_count_val = min(MAX_PROOF_REFS, proof_count_val)
        evolution_tup = _parse_str_tuple(
            [self._scrub(str(x)) for x in _parse_str_tuple(raw_evo, limit=MAX_EVOLUTION_ENTRIES)],
            limit=MAX_EVOLUTION_ENTRIES,
            max_len=MAX_EVOLUTION_ENTRY_CHARS,
        )
        extra_fm = _strip_promoted_extra_keys(raw_extra_fm)

        default_imp = DEFAULT_IMPORTANCE_BY_KIND.get(kind, 0.7)
        imp = _clamp_importance(meta.get("importance"), default=default_imp)
        pinned_raw = meta.get("pinned")
        if pinned_raw is None or pinned_raw == "":
            pinned = (not self.flat_layout) and (kind in CORE_MEMORY_KINDS)
        else:
            pinned = _parse_bool(pinned_raw, default=False)
        if trust_tier < TRUST_TIER_CONFIRMED:
            pinned = False

        created_at = str(meta.get("created_at") or "").strip()
        updated_at = str(meta.get("updated_at") or created_at).strip()
        toks = self._note_token_set(
            text=clean_body,
            why=why_str,
            triggers=triggers_tup,
            entities=entities_tup,
            tags=tags_tup,
            related_sources=norm_srcs,
            rejected_options=rejected_tup,
        )
        return MemoryNote(
            note_id=str(meta.get("id") or path.stem),
            kind=kind,
            status=status,
            author=str(meta.get("author") or ("human" if not fm else "agent")),
            created_at=created_at,
            related_sources=norm_srcs,
            tags=tags_tup,
            text=clean_body,
            file_path=path,
            tokens=toks,
            scope=scope,
            project=proj_val,
            agent=agent_val,
            pinned=pinned,
            importance=imp,
            updated_at=updated_at,
            valid_from=str(meta.get("valid_from") or created_at).strip(),
            valid_until=str(meta.get("valid_until") or "").strip(),
            expires_at=str(meta.get("expires_at") or "").strip(),
            supersedes=str(meta.get("supersedes") or "").strip(),
            superseded_by=str(meta.get("superseded_by") or "").strip(),
            consolidated_into=str(meta.get("consolidated_into") or "").strip(),
            why=why_str,
            triggers=triggers_tup,
            entities=entities_tup,
            trust_tier=trust_tier,
            rejected_options=rejected_tup,
            extra_fm=extra_fm,
            proof_count=proof_count_val,
            proof_refs=proof_refs_tup,
            evolution=evolution_tup,
            occurred_start=occ_start_val,
            occurred_end=occ_end_val,
        )

    @staticmethod
    def _note_token_set(
        *,
        text: str,
        why: str = "",
        triggers: Sequence[str] = (),
        entities: Sequence[str] = (),
        tags: Sequence[str] = (),
        related_sources: Sequence[str] = (),
        rejected_options: Sequence[str] = (),
    ) -> frozenset[str]:
        blob = " ".join(
            x
            for x in (
                text,
                why,
                " ".join(triggers),
                " ".join(entities),
                " ".join(tags),
                " ".join(related_sources),
                " ".join(rejected_options),
            )
            if x
        )
        return frozenset(tokenize(blob))

    # -- SQLite WAL FTS5 index management ----------------------------------- #

    def _connect(self) -> sqlite3.Connection:
        self._index_dir.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(
            str(self._db_path),
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            con.execute("PRAGMA busy_timeout=10000;")
            con.execute("PRAGMA journal_mode=WAL;")
            con.execute("PRAGMA synchronous=NORMAL;")
            return con
        except Exception:
            con.close()
            raise

    def _connect_ro(self) -> sqlite3.Connection:
        uri = f"{self._db_path.as_uri()}?mode=ro"
        con = sqlite3.connect(
            uri,
            uri=True,
            timeout=10.0,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            con.execute("PRAGMA busy_timeout=10000;")
            return con
        except Exception:
            con.close()
            raise

    @contextmanager
    def _open_ro(self) -> Iterator[sqlite3.Connection]:
        con = self._connect_ro()
        try:
            yield con
        finally:
            con.close()

    @staticmethod
    def _begin_immediate(con: sqlite3.Connection) -> None:
        con.execute("BEGIN IMMEDIATE")

    @staticmethod
    def _commit(con: sqlite3.Connection) -> None:
        con.execute("COMMIT")

    @staticmethod
    def _rollback(con: sqlite3.Connection) -> None:
        try:
            if con.in_transaction:
                con.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    @staticmethod
    def _init_schema(con: sqlite3.Connection) -> None:
        stmts = (
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                file_path TEXT NOT NULL,
                file_mtime_ns INTEGER NOT NULL,
                kind TEXT NOT NULL,
                scope TEXT NOT NULL,
                project TEXT NOT NULL DEFAULT '',
                agent TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                pinned INTEGER NOT NULL DEFAULT 0,
                importance REAL NOT NULL DEFAULT 0.7,
                author TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                valid_from TEXT NOT NULL DEFAULT '',
                valid_until TEXT NOT NULL DEFAULT '',
                expires_at TEXT NOT NULL DEFAULT '',
                supersedes TEXT NOT NULL DEFAULT '',
                superseded_by TEXT NOT NULL DEFAULT '',
                consolidated_into TEXT NOT NULL DEFAULT '',
                why TEXT NOT NULL DEFAULT '',
                triggers_json TEXT NOT NULL DEFAULT '[]',
                entities_json TEXT NOT NULL DEFAULT '[]',
                tags_json TEXT NOT NULL DEFAULT '[]',
                related_sources_json TEXT NOT NULL DEFAULT '[]',
                text TEXT NOT NULL,
                tokens_json TEXT NOT NULL DEFAULT '[]',
                access_count INTEGER NOT NULL DEFAULT 0,
                last_accessed_at TEXT NOT NULL DEFAULT '',
                trust_tier INTEGER NOT NULL DEFAULT 2,
                extra_fm_json TEXT NOT NULL DEFAULT '{}',
                rejected_options_json TEXT NOT NULL DEFAULT '[]',
                proof_count INTEGER NOT NULL DEFAULT 1,
                proof_refs_json TEXT NOT NULL DEFAULT '[]',
                evolution_json TEXT NOT NULL DEFAULT '[]',
                occurred_start TEXT NOT NULL DEFAULT '',
                occurred_end TEXT NOT NULL DEFAULT ''
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_mem_filter ON memories(status, scope, project, kind)",
            "CREATE INDEX IF NOT EXISTS idx_mem_pinned ON memories(status, pinned, importance)",
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS fts_memories USING fts5(
                id UNINDEXED,
                triggers,
                entities,
                tags,
                body,
                tokenize='ascii'
            )
            """,
        )
        for stmt in stmts:
            con.execute(stmt)
        con.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
            (str(MEMORY_SCHEMA_VERSION),),
        )

    @staticmethod
    def _ensure_optional_columns(con: sqlite3.Connection) -> None:
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info('memories')").fetchall()}
        if "trust_tier" not in cols:
            con.execute("ALTER TABLE memories ADD COLUMN trust_tier INTEGER NOT NULL DEFAULT 2")
        if "extra_fm_json" not in cols:
            con.execute("ALTER TABLE memories ADD COLUMN extra_fm_json TEXT NOT NULL DEFAULT '{}'")
        if "rejected_options_json" not in cols:
            con.execute("ALTER TABLE memories ADD COLUMN rejected_options_json TEXT NOT NULL DEFAULT '[]'")
        if "proof_count" not in cols:
            con.execute("ALTER TABLE memories ADD COLUMN proof_count INTEGER NOT NULL DEFAULT 1")
        if "proof_refs_json" not in cols:
            con.execute("ALTER TABLE memories ADD COLUMN proof_refs_json TEXT NOT NULL DEFAULT '[]'")
        if "evolution_json" not in cols:
            con.execute("ALTER TABLE memories ADD COLUMN evolution_json TEXT NOT NULL DEFAULT '[]'")
        if "occurred_start" not in cols:
            con.execute("ALTER TABLE memories ADD COLUMN occurred_start TEXT NOT NULL DEFAULT ''")
        if "occurred_end" not in cols:
            con.execute("ALTER TABLE memories ADD COLUMN occurred_end TEXT NOT NULL DEFAULT ''")

    def _schema_ok(self, con: sqlite3.Connection) -> bool:
        try:
            row = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if not row or str(row[0]) != str(MEMORY_SCHEMA_VERSION):
                return False
            cols = {str(r[1]) for r in con.execute("PRAGMA table_info('memories')").fetchall()}
            return {"id", "triggers_json", "entities_json", "tokens_json", "access_count"}.issubset(cols)
        except sqlite3.Error:
            return False

    @staticmethod
    def _fts_fields(note: MemoryNote) -> tuple[str, str, str, str]:
        trig_toks = tokenize(" ".join(note.triggers))
        ent_toks = tokenize(" ".join(note.entities))
        tag_toks = tokenize(" ".join(note.tags))
        body_toks = tokenize(
            " ".join(
                x
                for x in (
                    note.text,
                    note.why,
                    " ".join(note.related_sources),
                    " ".join(note.rejected_options),
                )
                if x
            )
        )
        return (
            " ".join(encode_fts_token(t) for t in trig_toks),
            " ".join(encode_fts_token(t) for t in ent_toks),
            " ".join(encode_fts_token(t) for t in tag_toks),
            " ".join(encode_fts_token(t) for t in body_toks),
        )

    def _upsert_sql_row(self, con: sqlite3.Connection, note: MemoryNote, mtime_ns: int) -> None:
        rel_path = note.file_path.relative_to(self.root_dir).as_posix()
        prev = con.execute(
            "SELECT access_count, last_accessed_at FROM memories WHERE id=?",
            (note.note_id,),
        ).fetchone()
        acc_cnt = int(prev[0]) if prev else note.access_count
        last_acc = str(prev[1]) if prev else note.last_accessed_at
        note.access_count = acc_cnt
        note.last_accessed_at = last_acc

        clean_extra = _strip_promoted_extra_keys(note.extra_fm)
        con.execute(
            """
            INSERT OR REPLACE INTO memories (
                id, file_path, file_mtime_ns, kind, scope, project, agent, status,
                pinned, importance, author, created_at, updated_at, valid_from, valid_until,
                expires_at, supersedes, superseded_by, consolidated_into, why,
                triggers_json, entities_json, tags_json, related_sources_json,
                text, tokens_json, access_count, last_accessed_at,
                trust_tier, extra_fm_json, rejected_options_json,
                proof_count, proof_refs_json, evolution_json,
                occurred_start, occurred_end
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                note.note_id,
                rel_path,
                int(mtime_ns),
                note.kind,
                note.scope,
                note.project,
                note.agent,
                note.status,
                1 if note.pinned else 0,
                float(note.importance),
                note.author,
                note.created_at,
                note.updated_at or note.created_at,
                note.valid_from,
                note.valid_until,
                note.expires_at,
                note.supersedes,
                note.superseded_by,
                note.consolidated_into,
                note.why,
                json.dumps(list(note.triggers), ensure_ascii=False),
                json.dumps(list(note.entities), ensure_ascii=False),
                json.dumps(list(note.tags), ensure_ascii=False),
                json.dumps(list(note.related_sources), ensure_ascii=False),
                note.text,
                json.dumps(sorted(note.tokens), ensure_ascii=False),
                acc_cnt,
                last_acc,
                _normalize_trust_tier(note.trust_tier),
                json.dumps(clean_extra, ensure_ascii=False),
                json.dumps(list(note.rejected_options), ensure_ascii=False),
                _parse_proof_count(note.proof_count, default=1),
                json.dumps(list(note.proof_refs[:MAX_PROOF_REFS]), ensure_ascii=False),
                json.dumps(list(note.evolution[-MAX_EVOLUTION_ENTRIES:]), ensure_ascii=False),
                coerce_occurred_iso(note.occurred_start, role="start", strict=False),
                coerce_occurred_iso(note.occurred_end, role="end", strict=False),
            ),
        )
        con.execute("DELETE FROM fts_memories WHERE id=?", (note.note_id,))
        f_trig, f_ent, f_tag, f_body = self._fts_fields(note)
        con.execute(
            "INSERT INTO fts_memories(id, triggers, entities, tags, body) VALUES (?, ?, ?, ?, ?)",
            (note.note_id, f_trig, f_ent, f_tag, f_body),
        )

    @staticmethod
    def _delete_sql_row(con: sqlite3.Connection, note_id: str) -> None:
        con.execute("DELETE FROM memories WHERE id=?", (note_id,))
        con.execute("DELETE FROM fts_memories WHERE id=?", (note_id,))

    def _row_to_note(self, row: tuple[Any, ...]) -> MemoryNote:
        (
            note_id,
            rel_path,
            _mtime_ns,
            kind,
            scope,
            project,
            agent,
            status,
            pinned,
            importance,
            author,
            created_at,
            updated_at,
            valid_from,
            valid_until,
            expires_at,
            supersedes,
            superseded_by,
            consolidated_into,
            why,
            triggers_json,
            entities_json,
            tags_json,
            related_sources_json,
            text,
            tokens_json,
            access_count,
            last_accessed_at,
            trust_tier_raw,
            extra_fm_json,
            rejected_options_json,
            proof_count_raw,
            proof_refs_json,
            evolution_json,
            occurred_start_raw,
            occurred_end_raw,
        ) = row
        clean_text = self._scrub(str(text))
        clean_why = self._scrub(str(why or ""))
        tier = _normalize_trust_tier(trust_tier_raw, default=TRUST_TIER_CONFIRMED)
        try:
            raw_efm = json.loads(extra_fm_json or "{}")
            raw_extra_fm = raw_efm if isinstance(raw_efm, dict) else {}
        except ValueError:
            raw_extra_fm = {}
        try:
            raw_rej = json.loads(rejected_options_json or "[]")
            rej_opts = tuple(self._scrub(str(r)) for r in raw_rej if str(r).strip()) if isinstance(raw_rej, list) else ()
        except ValueError:
            rej_opts = ()
        p_refs = tuple(dict.fromkeys(_parse_str_tuple(proof_refs_json, limit=MAX_PROOF_REFS)))
        if not p_refs and "proof_refs" in raw_extra_fm:
            p_refs = tuple(dict.fromkeys(_parse_str_tuple(raw_extra_fm.get("proof_refs"), limit=MAX_PROOF_REFS)))
        p_cnt = _parse_proof_count(proof_count_raw, default=1)
        if p_cnt == 1 and "proof_count" in raw_extra_fm:
            p_cnt = _parse_proof_count(raw_extra_fm.get("proof_count"), default=1)
        p_cnt = min(MAX_PROOF_REFS, max(p_cnt, len(p_refs) or 1))
        evo_raw_tup = _parse_str_tuple(evolution_json, limit=MAX_EVOLUTION_ENTRIES, max_len=MAX_EVOLUTION_ENTRY_CHARS)
        if not evo_raw_tup and "evolution" in raw_extra_fm:
            evo_raw_tup = _parse_str_tuple(raw_extra_fm.get("evolution"), limit=MAX_EVOLUTION_ENTRIES, max_len=MAX_EVOLUTION_ENTRY_CHARS)
        evo_tup = tuple(self._scrub(x) for x in evo_raw_tup)
        occ_s = coerce_occurred_iso(occurred_start_raw, role="start", strict=False)
        if not occ_s and "occurred_start" in raw_extra_fm:
            occ_s = coerce_occurred_iso(raw_extra_fm.get("occurred_start"), role="start", strict=False)
        occ_e = coerce_occurred_iso(occurred_end_raw, role="end", strict=False)
        if not occ_e and "occurred_end" in raw_extra_fm:
            occ_e = coerce_occurred_iso(raw_extra_fm.get("occurred_end"), role="end", strict=False)
        if occ_s and occ_e:
            try:
                if parse_temporal_bound(occ_e, role="end") < parse_temporal_bound(occ_s, role="start"):
                    occ_e = ""
            except ValueError:
                occ_e = ""
        extra_fm = _strip_promoted_extra_keys(raw_extra_fm)
        eff_pinned = bool(pinned) and (tier >= TRUST_TIER_CONFIRMED)
        return MemoryNote(
            note_id=str(note_id),
            kind=str(kind),
            status=str(status),
            author=str(author),
            created_at=str(created_at),
            related_sources=tuple(self._scrub(str(s)) for s in json.loads(related_sources_json or "[]")),
            tags=tuple(self._scrub(str(t)) for t in json.loads(tags_json or "[]")),
            text=clean_text,
            file_path=self.root_dir / str(rel_path),
            tokens=frozenset(json.loads(tokens_json or "[]")),
            scope=str(scope),
            project=self._scrub(str(project or "")),
            agent=self._scrub(str(agent or "")),
            pinned=eff_pinned,
            importance=float(importance),
            updated_at=str(updated_at or created_at),
            valid_from=str(valid_from or ""),
            valid_until=str(valid_until or ""),
            expires_at=str(expires_at or ""),
            supersedes=str(supersedes or ""),
            superseded_by=str(superseded_by or ""),
            consolidated_into=str(consolidated_into or ""),
            why=clean_why,
            triggers=tuple(self._scrub(str(t)) for t in json.loads(triggers_json or "[]")),
            entities=tuple(self._scrub(str(e)) for e in json.loads(entities_json or "[]")),
            access_count=int(access_count or 0),
            last_accessed_at=str(last_accessed_at or ""),
            trust_tier=tier,
            rejected_options=rej_opts,
            extra_fm=extra_fm,
            proof_count=p_cnt,
            proof_refs=p_refs,
            evolution=evo_tup,
            occurred_start=occ_s,
            occurred_end=occ_e,
        )

    def _load_all_from_sql(self, con: sqlite3.Connection) -> dict[str, MemoryNote]:
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info('memories')").fetchall()}
        tier_sel = "trust_tier" if "trust_tier" in cols else "2 AS trust_tier"
        efm_sel = "extra_fm_json" if "extra_fm_json" in cols else "'{}' AS extra_fm_json"
        rej_sel = "rejected_options_json" if "rejected_options_json" in cols else "'[]' AS rejected_options_json"
        pcnt_sel = "proof_count" if "proof_count" in cols else "1 AS proof_count"
        prefs_sel = "proof_refs_json" if "proof_refs_json" in cols else "'[]' AS proof_refs_json"
        evo_sel = "evolution_json" if "evolution_json" in cols else "'[]' AS evolution_json"
        occs_sel = "occurred_start" if "occurred_start" in cols else "'' AS occurred_start"
        occe_sel = "occurred_end" if "occurred_end" in cols else "'' AS occurred_end"
        rows = con.execute(
            f"""
            SELECT id, file_path, file_mtime_ns, kind, scope, project, agent, status,
                   pinned, importance, author, created_at, updated_at, valid_from, valid_until,
                   expires_at, supersedes, superseded_by, consolidated_into, why,
                   triggers_json, entities_json, tags_json, related_sources_json,
                   text, tokens_json, access_count, last_accessed_at,
                   {tier_sel}, {efm_sel}, {rej_sel}, {pcnt_sel}, {prefs_sel}, {evo_sel},
                   {occs_sel}, {occe_sel}
            FROM memories
            """
        ).fetchall()
        out: dict[str, MemoryNote] = {}
        for r in rows:
            n = self._row_to_note(r)
            out[n.note_id] = n
        return out

    def _unlink_corrupt_db(self) -> None:
        for p in (
            self._db_path,
            Path(f"{self._db_path}-wal"),
            Path(f"{self._db_path}-shm"),
        ):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

    def _sync_locked_attempt(
        self,
        sig: str,
        disk_entries: list[tuple[Path, int]],
        *,
        force_rebuild: bool,
    ) -> tuple[sqlite3.Connection, dict[str, MemoryNote]]:
        con = self._connect()
        try:
            self._begin_immediate(con)
            if not self._schema_ok(con):
                for tbl in ("meta", "memories", "fts_memories"):
                    con.execute(f"DROP TABLE IF EXISTS {tbl}")
                self._init_schema(con)
                db_sig = ""
            else:
                self._ensure_optional_columns(con)
                row = con.execute("SELECT value FROM meta WHERE key='last_sync_sig'").fetchone()
                db_sig = str(row[0]) if row else ""

            if force_rebuild or db_sig != sig:
                existing_rows = {
                    str(r[1]): (str(r[0]), int(r[2]))
                    for r in con.execute("SELECT id, file_path, file_mtime_ns FROM memories").fetchall()
                }
                disk_rel_map: dict[str, tuple[Path, int]] = {
                    p.relative_to(self.root_dir).as_posix(): (p, mtime_ns)
                    for p, mtime_ns in disk_entries
                }
                for rel_p, (old_id, _old_mtime) in existing_rows.items():
                    if rel_p not in disk_rel_map:
                        self._delete_sql_row(con, old_id)

                # Seed active ID ownership from unchanged rows so stem fallback collisions
                # across directories never silently overwrite each other in SQLite.
                active_owners: dict[str, str] = {}
                collisions: list[dict[str, str]] = []
                for rel_p, (_p, mtime_ns) in disk_rel_map.items():
                    prev = existing_rows.get(rel_p)
                    if prev is not None and prev[1] == mtime_ns and not force_rebuild:
                        owner_id = prev[0]
                        if owner_id not in active_owners:
                            active_owners[owner_id] = rel_p

                for rel_p, (p, mtime_ns) in disk_rel_map.items():
                    prev = existing_rows.get(rel_p)
                    if prev is not None and prev[1] == mtime_ns and not force_rebuild:
                        continue
                    note = self._parse_markdown_note(p)
                    if note is None:
                        if prev is not None and active_owners.get(prev[0]) in {None, rel_p}:
                            self._delete_sql_row(con, prev[0])
                        continue
                    eff_id = note.note_id
                    if eff_id in active_owners and active_owners[eff_id] != rel_p:
                        orig_id = eff_id
                        owner_rel = active_owners[orig_id]
                        salt = hashlib.sha256(rel_p.encode("utf-8")).hexdigest()[:6]
                        eff_id = f"{orig_id}--{salt}"
                        suffix_idx = 1
                        while eff_id in active_owners and active_owners[eff_id] != rel_p:
                            eff_id = f"{orig_id}--{salt}-{suffix_idx}"
                            suffix_idx += 1
                        collisions.append({
                            "id": orig_id,
                            "assigned_id": eff_id,
                            "path": rel_p,
                            "collides_with": owner_rel,
                        })
                        note = replace(note, note_id=eff_id)
                    active_owners[note.note_id] = rel_p
                    if prev is not None and prev[0] != note.note_id and active_owners.get(prev[0]) in {None, rel_p}:
                        self._delete_sql_row(con, prev[0])
                    self._upsert_sql_row(con, note, mtime_ns)

                self._id_collisions = collisions
                con.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES('last_sync_sig', ?)",
                    (sig,),
                )
            self._commit(con)

            notes_map = self._load_all_from_sql(con)
            self._notes_by_id = notes_map
            self._cached_sig = sig
            return con, notes_map
        except Exception:
            self._rollback(con)
            con.close()
            raise

    def _sync_locked(self, *, force_rebuild: bool = False) -> tuple[sqlite3.Connection, dict[str, MemoryNote]]:
        sig, disk_entries = self._compute_disk_signature()
        try:
            return self._sync_locked_attempt(sig, disk_entries, force_rebuild=force_rebuild)
        except sqlite3.DatabaseError:
            self._unlink_corrupt_db()
            return self._sync_locked_attempt(sig, disk_entries, force_rebuild=True)

    def _ensure_synced(self) -> dict[str, MemoryNote]:
        sig, _ = self._compute_disk_signature(include_entries=False)
        with self._lock:
            if self._cached_sig == sig and self._db_path.is_file():
                return dict(self._notes_by_id)

        if not self.root_dir.exists() and not self._db_path.exists():
            with self._lock:
                self._notes_by_id = {}
                self._cached_sig = sig
            return {}

        if self._db_path.is_file():
            try:
                with self._open_ro() as con_ro:
                    if self._schema_ok(con_ro):
                        row = con_ro.execute("SELECT value FROM meta WHERE key='last_sync_sig'").fetchone()
                        db_sig = str(row[0]) if row else ""
                        if db_sig == sig:
                            notes_map = self._load_all_from_sql(con_ro)
                            with self._lock:
                                self._notes_by_id = notes_map
                                self._cached_sig = sig
                            return dict(notes_map)
            except sqlite3.Error:
                pass

        with file_lock(self._lock_path, blocking=True):
            with self._lock:
                con, notes_map = self._sync_locked()
                with closing(con):
                    return dict(notes_map)

    def rebuild_index(self) -> int:
        """Force full SQLite FTS5 rebuild from Markdown files on disk."""
        with file_lock(self._lock_path, blocking=True):
            with self._lock:
                con, notes_map = self._sync_locked(force_rebuild=True)
                with closing(con):
                    pass
                if not self.flat_layout:
                    self._write_core_file_locked(list(notes_map.values()))
                return len(notes_map)

    # -- Path resolution for new notes ------------------------------------- #

    def _target_dir_for(self, scope: str, project: str, agent: str) -> Path:
        if self.flat_layout:
            return self.root_dir
        if scope == "project" and project:
            pdir = self.root_dir / "projects" / project_dir_name(project)
            pdir.mkdir(parents=True, exist_ok=True)
            meta_p = pdir / "_project.json"
            if not meta_p.is_file():
                now_iso = _iso_utc()
                atomic_write_text(
                    meta_p,
                    json.dumps(
                        {
                            "project": project,
                            "display_name": project_display_name(project),
                            "status": "active",
                            "known_paths": [],
                            "last_active_at": now_iso,
                            "updated_at": now_iso,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                )
            return pdir
        if scope == "agent" and agent:
            adir = self.root_dir / "agents" / _safe_slug(agent, fallback="agent")
            adir.mkdir(parents=True, exist_ok=True)
            return adir
        gdir = self.root_dir / "global"
        gdir.mkdir(parents=True, exist_ok=True)
        return gdir

    # -- Project Lifecycle Management (90d dormancy / manual archive) ------- #

    def _project_meta_path(self, project_key: str) -> Path:
        return self.root_dir / "projects" / project_dir_name(project_key) / "_project.json"

    def _read_project_meta_raw(self, project_key: str) -> dict[str, Any]:
        if self.flat_layout or not project_key:
            return {}
        pdir = self.root_dir / "projects" / project_dir_name(project_key)
        for cand in (pdir / "_project.json", pdir / "project.json"):
            if cand.is_file():
                try:
                    loaded = json.loads(cand.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        return loaded
                except (OSError, ValueError):
                    return {}
        return {}

    def _write_project_meta_unlocked(self, project_key: str, data: dict[str, Any]) -> None:
        if self.flat_layout or not project_key:
            return
        meta_p = self._project_meta_path(project_key)
        meta_p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(meta_p, json.dumps(data, ensure_ascii=False, indent=2))

    def _touch_project_unlocked(
        self,
        project_key: str,
        *,
        project_path: str = "",
        now_iso: str = "",
        reactivate: bool = True,
        reactivate_archived: bool = False,
    ) -> dict[str, Any]:
        if self.flat_layout or not project_key:
            return {}
        ts_iso = to_shanghai_iso(now_iso) if now_iso else _iso_utc()
        raw = dict(self._read_project_meta_raw(project_key))
        raw["project"] = project_key
        raw["display_name"] = project_display_name(project_key)

        known = [str(p).strip() for p in (raw.get("known_paths") or []) if str(p).strip()]
        if project_path and project_path.strip():
            try:
                resolved_p = Path(project_path).expanduser().resolve()
                if resolved_p.is_dir():
                    rp_str = str(resolved_p)
                    known = [rp_str] + [p for p in known if p != rp_str]
            except OSError:
                pass
        raw["known_paths"] = known[:8]

        cur_status = str(raw.get("status") or "active").strip().lower()
        if cur_status not in VALID_PROJECT_STATUSES:
            cur_status = "active"
        if cur_status == "dormant" and reactivate:
            raw["status"] = "active"
            raw["status_reason"] = "reactivated_on_activity"
            raw["status_updated_at"] = ts_iso
        elif cur_status == "archived" and reactivate_archived:
            raw["status"] = "active"
            raw["status_reason"] = "reactivated_on_write"
            raw["status_updated_at"] = ts_iso
        else:
            raw["status"] = cur_status

        if raw["status"] == "active" or not raw.get("last_active_at"):
            raw["last_active_at"] = ts_iso
        raw["updated_at"] = ts_iso
        self._write_project_meta_unlocked(project_key, raw)
        return raw

    def _evaluate_project_lifecycle(
        self,
        project_key: str,
        *,
        notes: Sequence[MemoryNote],
        now: dt.datetime,
        dormant_days: int = DEFAULT_PROJECT_DORMANT_DAYS,
        as_of_active: bool = False,
    ) -> dict[str, Any]:
        raw = self._read_project_meta_raw(project_key)
        disp = project_display_name(str(raw.get("display_name") or project_key))
        stored_status = str(raw.get("status") or "active").strip().lower()
        if stored_status not in VALID_PROJECT_STATUSES:
            stored_status = "active"
        stored_reason = str(raw.get("status_reason") or "").strip()
        status_updated_raw = str(raw.get("status_updated_at") or "").strip()
        if as_of_active and stored_status in {"archived", "dormant"} and status_updated_raw:
            parsed_su = _parse_iso_utc(status_updated_raw)
            if parsed_su is not None and parsed_su > now:
                stored_status = "active"
                stored_reason = ""

        known_paths = [str(p).strip() for p in (raw.get("known_paths") or []) if str(p).strip()]
        existing_paths = [p for p in known_paths if Path(p).is_dir()]
        raw_dd = raw.get("dormant_days")
        eff_dormant_days = max(1, int(raw_dd if raw_dd is not None else (dormant_days or DEFAULT_PROJECT_DORMANT_DAYS)))

        note_latest = _latest_activity_iso(
            *(_latest_activity_iso(n.last_accessed_at, n.updated_at, n.created_at) for n in notes)
        )
        raw_last = str(raw.get("last_active_at") or "").strip()
        if not raw_last and stored_status == "active":
            raw_last = str(raw.get("updated_at") or "").strip()
        last_active_at = _latest_activity_iso(raw_last, note_latest)

        if stored_status == "archived":
            eff_status = "archived"
            eff_reason = stored_reason or "manual_archive"
        elif stored_status == "dormant":
            eff_status = "dormant"
            eff_reason = stored_reason or "manual_dormant"
        else:
            if not as_of_active and known_paths and not existing_paths:
                eff_status = "dormant"
                eff_reason = "paths_missing"
            elif last_active_at:
                parsed_last = _parse_iso_utc(last_active_at)
                if parsed_last is not None and (now - parsed_last).total_seconds() / 86400.0 >= eff_dormant_days:
                    eff_status = "dormant"
                    eff_reason = f"inactive>{eff_dormant_days}d"
                else:
                    eff_status = "active"
                    eff_reason = ""
            else:
                eff_status = "active"
                eff_reason = ""

        active_cnt = sum(
            1 for n in notes if n.status == "active" and not _is_expired(n.expires_at, now)
        )
        return {
            "project": project_key,
            "display_name": disp,
            "status": eff_status,
            "stored_status": stored_status,
            "reason": eff_reason,
            "known_paths": known_paths,
            "existing_paths": existing_paths,
            "last_active_at": to_shanghai_iso(last_active_at),
            "status_updated_at": to_shanghai_iso(str(raw.get("status_updated_at") or "")),
            "dormant_days": eff_dormant_days,
            "active_notes": active_cnt,
            "total_notes": len(notes),
        }

    def _collect_project_lifecycles(
        self,
        notes_map: dict[str, MemoryNote],
        *,
        now: dt.datetime | None = None,
        dormant_days: int = DEFAULT_PROJECT_DORMANT_DAYS,
        as_of_active: bool = False,
    ) -> dict[str, dict[str, Any]]:
        if self.flat_layout:
            return {}
        now_dt = now or _utc_now()
        grouped: dict[str, list[MemoryNote]] = {}
        for n in notes_map.values():
            if n.scope == "project" and n.project:
                grouped.setdefault(n.project, []).append(n)

        p_root = self.root_dir / "projects"
        if p_root.is_dir() and not p_root.is_symlink():
            for child in sorted(p_root.iterdir()):
                if not child.is_dir() or child.is_symlink():
                    continue
                for cand in (child / "_project.json", child / "project.json"):
                    if cand.is_file():
                        try:
                            loaded = json.loads(cand.read_text(encoding="utf-8"))
                            pk = str(loaded.get("project") or "").strip() if isinstance(loaded, dict) else ""
                            if pk and pk not in grouped:
                                grouped[pk] = []
                        except (OSError, ValueError):
                            pass
                        break

        return {
            pk: self._evaluate_project_lifecycle(
                pk,
                notes=pnotes,
                now=now_dt,
                dormant_days=dormant_days,
                as_of_active=as_of_active,
            )
            for pk, pnotes in grouped.items()
        }

    def list_projects(self, *, dormant_days: int = DEFAULT_PROJECT_DORMANT_DAYS) -> list[dict[str, Any]]:
        """List all tracked projects with their computed lifecycle status."""
        if self.flat_layout:
            return []
        notes_map = self._ensure_synced()
        lifecycles = self._collect_project_lifecycles(notes_map, now=_utc_now(), dormant_days=dormant_days)
        order = {"active": 0, "dormant": 1, "archived": 2}
        rows = list(lifecycles.values())
        rows.sort(
            key=lambda p: (
                order.get(p["status"], 3),
                -parse_iso_epoch(p.get("last_active_at") or ""),
                p["project"],
            )
        )
        return rows

    def get_project_status(self, project_key: str, *, dormant_days: int = DEFAULT_PROJECT_DORMANT_DAYS) -> dict[str, Any]:
        """Return evaluated lifecycle metadata for a single project key."""
        pk = (project_key or "").strip()
        if not pk or self.flat_layout:
            return {}
        notes_map = self._ensure_synced()
        pnotes = [n for n in notes_map.values() if n.scope == "project" and n.project == pk]
        return self._evaluate_project_lifecycle(pk, notes=pnotes, now=_utc_now(), dormant_days=dormant_days)

    def touch_project(
        self,
        project_key: str,
        *,
        project_path: str = "",
        reactivate: bool = True,
    ) -> dict[str, Any]:
        """Record activity/local workspace path for a project (creates or updates ``_project.json``)."""
        pk = (project_key or "").strip()
        if self.flat_layout or not pk:
            return {}
        self.root_dir.mkdir(parents=True, exist_ok=True)
        with file_lock(self._lock_path, blocking=True):
            with self._lock:
                return self._touch_project_unlocked(
                    pk,
                    project_path=project_path,
                    now_iso=_iso_utc(),
                    reactivate=reactivate,
                    reactivate_archived=False,
                )

    def resolve_tracked_project_key(self, name_or_key: str) -> str:
        """Resolve a user-supplied project key, path, or display name to a canonical tracked key."""
        raw = (name_or_key or "").strip()
        if not raw:
            return ""
        tracked = self.list_projects()
        tracked_keys = {p["project"] for p in tracked}
        if raw in tracked_keys:
            return raw
        pk, _, src = resolve_project_key(raw)
        if pk and (pk in tracked_keys or src != "explicit"):
            return pk
        low = raw.lower()
        matches = [p["project"] for p in tracked if (p.get("display_name") or "").lower() == low]
        if len(matches) == 1:
            return matches[0]
        return pk or raw

    def set_project_status(
        self,
        project_key: str,
        status: str,
        *,
        reason: str = "",
        dormant_days: int | None = None,
    ) -> dict[str, Any]:
        """Transition a project lifecycle state to ``active``, ``dormant``, or ``archived``."""
        if self.flat_layout:
            raise ValueError("Vault-scoped memory does not support project lifecycle transitions")
        st_norm = (status or "").strip().lower()
        if st_norm not in VALID_PROJECT_STATUSES:
            raise ValueError(f"Invalid project status '{status}'; choose from {sorted(VALID_PROJECT_STATUSES)}")
        pk = self.resolve_tracked_project_key(project_key)
        if not pk:
            raise ValueError("Project key must not be empty")

        now_iso = _iso_utc()
        self.root_dir.mkdir(parents=True, exist_ok=True)
        with file_lock(self._lock_path, blocking=True):
            with self._lock:
                _con, notes_map = self._sync_locked()
                with closing(_con):
                    raw = dict(self._read_project_meta_raw(pk))
                    raw["project"] = pk
                    raw["display_name"] = project_display_name(pk)
                    raw["status"] = st_norm
                    raw["status_reason"] = self._scrub((reason or "").strip()) or (
                        "manual_activate" if st_norm == "active" else f"manual_{st_norm}"
                    )
                    raw["status_updated_at"] = now_iso
                    if dormant_days is not None:
                        raw["dormant_days"] = max(1, int(dormant_days))
                    if st_norm == "active":
                        raw["last_active_at"] = now_iso
                    elif not raw.get("last_active_at"):
                        pnotes = [n for n in notes_map.values() if n.scope == "project" and n.project == pk]
                        note_latest = _latest_activity_iso(
                            *(_latest_activity_iso(n.last_accessed_at, n.updated_at, n.created_at) for n in pnotes)
                        )
                        raw["last_active_at"] = to_shanghai_iso(note_latest) or now_iso
                    raw["updated_at"] = now_iso
                    self._write_project_meta_unlocked(pk, raw)
                    self._write_core_file_locked(list(notes_map.values()))
        return self.get_project_status(pk)

    def archive_project(self, project_key: str, *, reason: str = "") -> dict[str, Any]:
        """Manually archive an obsolete or deleted project's memories without deleting files."""
        return self.set_project_status(
            project_key,
            "archived",
            reason=reason or "manual_archive",
        )

    def _write_note_file(self, note: MemoryNote) -> int:
        payload = _serialize_note(
            note_id=note.note_id,
            kind=note.kind,
            status=note.status,
            author=note.author,
            created_at=note.created_at,
            related_sources=note.related_sources,
            tags=note.tags,
            text=note.text,
            scope=note.scope,
            project=note.project,
            agent=note.agent,
            pinned=note.pinned,
            importance=note.importance,
            trust_tier=note.trust_tier,
            extra_fm=note.extra_fm,
            updated_at=note.updated_at or note.created_at,
            valid_from=note.valid_from,
            valid_until=note.valid_until,
            expires_at=note.expires_at,
            supersedes=note.supersedes,
            superseded_by=note.superseded_by,
            consolidated_into=note.consolidated_into,
            why=note.why,
            triggers=note.triggers,
            entities=note.entities,
            rejected_options=note.rejected_options,
            proof_count=note.proof_count,
            proof_refs=note.proof_refs,
            evolution=note.evolution,
            occurred_start=note.occurred_start,
            occurred_end=note.occurred_end,
        )
        atomic_write_text(note.file_path, payload)
        return int(note.file_path.stat().st_mtime_ns)

    # -- CORE.md generation ------------------------------------------------- #

    def render_core_markdown(self, notes: Sequence[MemoryNote] | None = None) -> str:
        all_notes = list(notes) if notes is not None else self.list_notes(status="active")
        now = _utc_now()
        proj_lifecycles: dict[str, dict[str, Any]] = {}
        if not self.flat_layout:
            proj_lifecycles = self._collect_project_lifecycles(
                {n.note_id: n for n in all_notes},
                now=now,
            )
        active = [
            n
            for n in all_notes
            if n.status == "active"
            and not _is_expired(n.expires_at, now)
            and not (
                not self.flat_layout
                and n.scope == "project"
                and n.project
                and (proj_lifecycles.get(n.project) or {}).get("status") in {"dormant", "archived"}
            )
        ]
        core = [
            n
            for n in active
            if n.trust_tier >= TRUST_TIER_CONFIRMED and (n.pinned or n.kind in CORE_MEMORY_KINDS)
        ]
        core.sort(
            key=lambda n: (
                0 if n.pinned else 1,
                {"rule": 0, "profile": 1, "preference": 2}.get(n.kind, 3),
                -n.importance,
                parse_iso_epoch(n.updated_at or n.created_at),
            ),
        )

        lines = [
            "# Core Memory (`CORE.md`)",
            "",
            "> Auto-generated summary of active `profile`, `preference`, `rule`, and `pinned` memories.",
            f"> Last updated: {_iso_utc(now)} | Active core items: {len(core)} | Total active: {len(active)}",
            "",
        ]
        sections = [
            ("Profile (Identity & Role)", [n for n in core if n.kind == "profile"]),
            ("Rules & Hard Constraints", [n for n in core if n.kind == "rule"]),
            ("Preferences & Working Style", [n for n in core if n.kind == "preference"]),
            (
                "Pinned Facts & Procedures",
                [n for n in core if n.kind not in CORE_MEMORY_KINDS],
            ),
        ]
        for heading, items in sections:
            if not items:
                continue
            lines.append(f"## {heading}")
            lines.append("")
            for n in items[:30]:
                scope_tag = f"{n.scope}:{n.project}" if (n.scope == "project" and n.project) else n.scope
                proof_badge = f" (×{n.proof_count})" if n.proof_count >= 2 else ""
                trig_s = f" *(triggers: {', '.join(n.triggers[:5])})*" if n.triggers else ""
                lines.append(f"- **[{n.note_id} | {scope_tag}]**{proof_badge} {n.text}{trig_s}")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def _write_core_file_locked(self, notes: Sequence[MemoryNote]) -> None:
        if self.flat_layout:
            return
        self.root_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self._core_path, self.render_core_markdown(notes))

    def read_core_markdown(self) -> str:
        notes = self.list_notes(status="active")
        if not self.flat_layout and self._core_path.is_file():
            try:
                return self._core_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
        return self.render_core_markdown(notes)

    # -- CRUD & Write Governance ------------------------------------------- #

    def list_notes(
        self,
        *,
        status: str | None = "active",
        scope: str | None = None,
        project: str | None = None,
        agent: str | None = None,
        kind: str | None = None,
        include_expired: bool = False,
        sort: str = "default",
    ) -> list[MemoryNote]:
        notes_map = self._ensure_synced()
        now = _utc_now()
        out: list[MemoryNote] = []
        for n in notes_map.values():
            if status is not None and n.status != status:
                continue
            if not include_expired and n.status == "active" and _is_expired(n.expires_at, now):
                continue
            if scope is not None and scope not in {"", "all"} and n.scope != scope:
                continue
            if project is not None and n.project != project:
                continue
            if agent is not None and n.agent != agent:
                continue
            if kind is not None and kind not in {"", "all"}:
                if n.kind != kind and _canonical_kind(n.kind) != _canonical_kind(kind):
                    continue
            out.append(n)
        sort_mode = (sort or "default").strip().lower()
        if sort_mode in {"updated_desc", "time_desc"}:
            out.sort(
                key=lambda x: (
                    parse_iso_epoch(x.updated_at or x.created_at),
                    parse_iso_epoch(x.created_at),
                    x.note_id,
                ),
                reverse=True,
            )
        elif sort_mode in {"updated_asc", "time_asc"}:
            out.sort(
                key=lambda x: (
                    parse_iso_epoch(x.updated_at or x.created_at),
                    parse_iso_epoch(x.created_at),
                    x.note_id,
                ),
            )
        elif sort_mode == "created_desc":
            out.sort(
                key=lambda x: (
                    parse_iso_epoch(x.created_at),
                    parse_iso_epoch(x.updated_at or x.created_at),
                    x.note_id,
                ),
                reverse=True,
            )
        elif sort_mode == "created_asc":
            out.sort(
                key=lambda x: (
                    parse_iso_epoch(x.created_at),
                    parse_iso_epoch(x.updated_at or x.created_at),
                    x.note_id,
                ),
            )
        else:
            out.sort(
                key=lambda x: (
                    x.pinned,
                    x.importance,
                    parse_iso_epoch(x.updated_at or x.created_at),
                    x.note_id,
                ),
                reverse=True,
            )
        return out

    def get_note(self, note_id: str) -> MemoryNote | None:
        notes_map = self._ensure_synced()
        return notes_map.get(note_id)

    def _find_dedup_and_conflicts(
        self,
        *,
        con: sqlite3.Connection,
        notes_map: dict[str, MemoryNote],
        text: str,
        tokens: frozenset[str],
        kind: str,
        scope: str,
        project: str,
        agent: str,
        entities: Sequence[str],
        related_sources: Sequence[str],
        can_access_fn: Callable[[MemoryNote], bool] | None = None,
    ) -> tuple[MemoryNote | None, list[dict[str, Any]]]:
        now = _utc_now()
        norm_new = _norm_for_dedup(text)
        can_new = _canonical_kind(kind)
        ent_low = {e.lower() for e in entities if e}
        src_set = set(related_sources)

        candidates: list[MemoryNote] = []
        for n in notes_map.values():
            if n.status != "active" or _is_expired(n.expires_at, now):
                continue
            if n.scope != scope or n.project != project or n.agent != agent:
                continue
            if can_access_fn is not None and not can_access_fn(n):
                continue
            candidates.append(n)

        if not candidates:
            return None, []

        # Narrow with FTS5 top hits + recent 25 in-scope notes
        fts_ids = self._fts_probe_ids(con, text, limit=12)
        cand_by_id = {n.note_id: n for n in candidates}
        pool: list[MemoryNote] = []
        seen_ids: set[str] = set()
        for nid in fts_ids:
            if nid in cand_by_id and nid not in seen_ids:
                pool.append(cand_by_id[nid])
                seen_ids.add(nid)
        recent = sorted(candidates, key=lambda x: parse_iso_epoch(x.updated_at or x.created_at), reverse=True)[:25]
        for n in recent:
            if n.note_id not in seen_ids:
                pool.append(n)
                seen_ids.add(n.note_id)

        best_merge: MemoryNote | None = None
        best_merge_sim = 0.0
        conflicts: list[tuple[int, float, float, MemoryNote, dict[str, Any]]] = []

        for n in pool:
            if _norm_for_dedup(n.text) == norm_new and set(n.related_sources) == src_set:
                return n, []

            inter = len(tokens & n.tokens)
            union = len(tokens | n.tokens)
            jaccard = (inter / union) if union > 0 else 0.0
            same_can = _canonical_kind(n.kind) == can_new
            shared_ent = bool(ent_low & {e.lower() for e in n.entities})
            rel_info = _classify_memory_relation(
                new_text=text,
                new_tokens=tokens,
                new_kind=kind,
                new_entities=entities,
                old_note=n,
            )
            rel = str(rel_info.get("relation") or "unrelated")

            if rel == "supersede" or rel_info.get("env_disjoint"):
                if rel == "supersede":
                    conf = float(rel_info.get("confidence") or 0.0)
                    tie_score = jaccard + (0.2 if shared_ent else 0.0)
                    conflicts.append((1, conf, tie_score, n, rel_info))
            elif (
                same_can
                and jaccard >= 0.82
                and set(n.related_sources) == src_set
                and jaccard > best_merge_sim
            ):
                best_merge = n
                best_merge_sim = jaccard
            elif rel == "conflict":
                conf = float(rel_info.get("confidence") or 0.0)
                tie_score = jaccard + (0.2 if shared_ent else 0.0)
                conflicts.append((0, conf, tie_score, n, rel_info))

        filtered_conflicts = (
            [c for c in conflicts if c[3].note_id != best_merge.note_id]
            if best_merge is not None
            else conflicts
        )
        filtered_conflicts.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
        sim_out = [
            {
                "id": n.note_id,
                "kind": n.kind,
                "text": n.text[:220],
                "updated_at": to_shanghai_iso(n.updated_at or n.created_at),
                "relation": rel_info["relation"],
                "confidence": rel_info["confidence"],
                "reason": rel_info["reason"],
                "trust_tier": n.trust_tier,
                "pinned": n.pinned,
            }
            for _, _, _, n, rel_info in filtered_conflicts[:3]
        ]
        if best_merge is not None:
            return best_merge, sim_out
        return None, sim_out

    # -- Conflict Queue & Resolution (.conflicts.jsonl) --------------------- #

    def _load_conflicts_unlocked(self) -> list[dict[str, Any]]:
        if not self._conflicts_path.is_file():
            return []
        records: list[dict[str, Any]] = []
        try:
            for line in self._conflicts_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line_s = line.strip()
                if not line_s:
                    continue
                try:
                    obj = json.loads(line_s)
                    if isinstance(obj, dict) and obj.get("conflict_id"):
                        records.append(obj)
                except ValueError:
                    continue
        except OSError:
            return []
        return records

    def _save_conflicts_unlocked(self, records: Sequence[dict[str, Any]]) -> None:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
        atomic_write_text(self._conflicts_path, payload)

    def _record_conflicts_unlocked(
        self,
        *,
        new_note: MemoryNote,
        similar_existing: Sequence[dict[str, Any]],
        now_utc: dt.datetime,
        blocked_reasons: dict[str, str] | None = None,
    ) -> list[str]:
        if not similar_existing:
            return []
        records = self._load_conflicts_unlocked()
        open_pairs = {
            (str(r.get("new_id") or ""), str(r.get("old_id") or "")): str(r.get("conflict_id") or "")
            for r in records
            if r.get("status") == "open"
        }
        ts_slug = slug_shanghai(now_utc)
        now_iso = _iso_utc(now_utc)
        added_ids: list[str] = []
        changed = False
        b_map = blocked_reasons or {}

        for sim in similar_existing:
            old_id = str(sim.get("id") or "").strip()
            if not old_id or old_id == new_note.note_id:
                continue
            pair = (new_note.note_id, old_id)
            if pair in open_pairs:
                added_ids.append(open_pairs[pair])
                continue
            dig = hashlib.sha256(f"{ts_slug}:{new_note.note_id}:{old_id}".encode("utf-8")).hexdigest()[:6]
            cid = f"cfl-{ts_slug}-{dig}"
            existing_ids = {str(r.get("conflict_id") or "") for r in records}
            while cid in existing_ids:
                dig = hashlib.sha256(f"{cid}:{os.urandom(4).hex()}".encode("utf-8")).hexdigest()[:6]
                cid = f"cfl-{ts_slug}-{dig}"
            records.append({
                "conflict_id": cid,
                "status": "open",
                "new_id": new_note.note_id,
                "old_id": old_id,
                "scope": new_note.scope,
                "project": new_note.project,
                "relation": str(sim.get("relation") or "conflict"),
                "confidence": float(sim.get("confidence") or 0.0),
                "reason": str(sim.get("reason") or "similar_topic_overlap"),
                "blocked_reason": str(b_map.get(old_id) or ""),
                "created_at": now_iso,
                "resolved_at": "",
                "decision": "",
                "resolution_reason": "",
            })
            added_ids.append(cid)
            open_pairs[pair] = cid
            changed = True

        if changed:
            self._save_conflicts_unlocked(records)
        return added_ids

    @staticmethod
    def _select_auto_supersede_candidate(
        *,
        similar_existing: Sequence[dict[str, Any]],
        notes_map: dict[str, MemoryNote],
        eff_tier: int,
        author_clean: str,
        from_inbox: bool = False,
        guard_pinned: bool = False,
    ) -> tuple[MemoryNote | None, dict[str, Any] | None, dict[str, str]]:
        sup_cands = [
            s for s in similar_existing
            if s.get("relation") == "supersede" and float(s.get("confidence") or 0.0) >= 0.75
        ]
        if not sup_cands:
            return None, None, {}

        if len(sup_cands) >= 2:
            c0 = float(sup_cands[0].get("confidence") or 0.0)
            c1 = float(sup_cands[1].get("confidence") or 0.0)
            if (c0 - c1) <= 0.05:
                return None, None, {
                    str(s.get("id") or ""): "ambiguous_multiple_candidates"
                    for s in sup_cands
                    if s.get("id")
                }

        top = sup_cands[0]
        old_id = str(top.get("id") or "").strip()
        old_note = notes_map.get(old_id)
        if old_note is None or not old_note.file_path.is_file() or old_note.status != "active":
            return None, None, {}

        if eff_tier < old_note.trust_tier:
            return None, None, {old_id: "trust_tier_guard"}

        is_auto_origin = from_inbox or author_clean in {"harvester", "dream"}
        if (is_auto_origin or guard_pinned) and old_note.pinned:
            reason = "pinned_core_guard" if old_note.kind in CORE_MEMORY_KINDS else "pinned_guard"
            return None, None, {old_id: reason}

        return old_note, dict(top), {}

    @staticmethod
    def _merge_skipped_conflict_entry(merge_target: MemoryNote) -> dict[str, Any]:
        return {
            "id": merge_target.note_id,
            "kind": merge_target.kind,
            "text": merge_target.text[:220],
            "updated_at": to_shanghai_iso(merge_target.updated_at or merge_target.created_at),
            "relation": "conflict",
            "confidence": 0.85,
            "reason": "similar_merge_skipped",
            "trust_tier": merge_target.trust_tier,
            "pinned": merge_target.pinned,
        }

    def list_conflicts(self, *, status: str = "open", project: str = "") -> list[dict[str, Any]]:
        """List detected write-time memory conflicts with note summaries."""
        if not self.root_dir.exists():
            return []
        notes_map = self._ensure_synced()
        records = self._load_conflicts_unlocked()
        st_filter = (status or "open").strip().lower()
        proj_filter = (project or "").strip()
        if proj_filter:
            proj_filter = self.resolve_tracked_project_key(proj_filter) if not self.flat_layout else proj_filter

        out: list[dict[str, Any]] = []
        for rec in records:
            rec_st = str(rec.get("status") or "open").strip().lower()
            new_n = notes_map.get(str(rec.get("new_id") or ""))
            old_n = notes_map.get(str(rec.get("old_id") or ""))
            both_active = bool(new_n and old_n and new_n.status == "active" and old_n.status == "active")
            if rec_st == "open" and not both_active:
                eff_st = "stale_closed"
            else:
                eff_st = rec_st

            if st_filter != "all":
                if st_filter == "open" and eff_st != "open":
                    continue
                if st_filter == "resolved" and eff_st not in {"resolved", "stale_closed"}:
                    continue

            rec_proj = str(rec.get("project") or "")
            if proj_filter and rec_proj != proj_filter:
                continue

            item = dict(rec)
            item["effective_status"] = eff_st
            item["created_at"] = to_shanghai_iso(str(rec.get("created_at") or ""))
            item["resolved_at"] = to_shanghai_iso(str(rec.get("resolved_at") or ""))
            if new_n is not None:
                item["new_note"] = {
                    "id": new_n.note_id,
                    "kind": new_n.kind,
                    "scope": new_n.scope,
                    "project": new_n.project,
                    "status": new_n.status,
                    "pinned": new_n.pinned,
                    "trust_tier": new_n.trust_tier,
                    "text": new_n.text[:240],
                    "updated_at": to_shanghai_iso(new_n.updated_at or new_n.created_at),
                }
            if old_n is not None:
                item["old_note"] = {
                    "id": old_n.note_id,
                    "kind": old_n.kind,
                    "scope": old_n.scope,
                    "project": old_n.project,
                    "status": old_n.status,
                    "pinned": old_n.pinned,
                    "trust_tier": old_n.trust_tier,
                    "text": old_n.text[:240],
                    "updated_at": to_shanghai_iso(old_n.updated_at or old_n.created_at),
                }
            out.append(item)

        out.sort(key=lambda x: (x.get("created_at") or "", x.get("conflict_id") or ""), reverse=True)
        return out

    def resolve_conflict(
        self,
        conflict_id: str,
        decision: str,
        *,
        reason: str = "",
    ) -> dict[str, Any]:
        """Resolve an open memory conflict with ``replace``, ``coexist``, or ``discard_new``."""
        cid = (conflict_id or "").strip()
        dec = (decision or "").strip().lower()
        if not cid:
            raise ValueError("conflict_id must not be empty")
        if dec not in VALID_CONFLICT_DECISIONS:
            raise ValueError(f"Invalid conflict decision '{decision}'; choose from {sorted(VALID_CONFLICT_DECISIONS)}")

        now_iso = _iso_utc()
        clean_reason = self._scrub((reason or "").strip())
        self.root_dir.mkdir(parents=True, exist_ok=True)
        with file_lock(self._lock_path, blocking=True):
            with self._lock:
                records = self._load_conflicts_unlocked()
                idx = next((i for i, r in enumerate(records) if str(r.get("conflict_id") or "") == cid), -1)
                if idx < 0:
                    raise ValueError(f"Conflict not found: {cid}")
                rec = dict(records[idx])
                new_id = str(rec.get("new_id") or "").strip()
                old_id = str(rec.get("old_id") or "").strip()

                con, notes_map = self._sync_locked()
                with closing(con):
                    new_note = notes_map.get(new_id)
                    old_note = notes_map.get(old_id)
                    if dec in {"replace", "discard_new"}:
                        rb_guard = _FileRollbackGuard()
                        if dec == "replace":
                            if old_note is None or not old_note.file_path.is_file():
                                raise ValueError(f"Old note not found for conflict replace: {old_id}")
                            if new_note is None or not new_note.file_path.is_file():
                                raise ValueError(f"New note not found for conflict replace: {new_id}")
                            if old_note.status != "active":
                                raise ValueError(f"Cannot replace non-active old note '{old_id}' (status={old_note.status})")
                            if new_note.status != "active":
                                raise ValueError(f"Cannot promote non-active new note '{new_id}' (status={new_note.status})")
                            rb_guard.snapshot(old_note.file_path)
                            rb_guard.snapshot(new_note.file_path)
                            rb_guard.snapshot(self._conflicts_path)
                        self._begin_immediate(con)
                        try:
                            if dec == "replace":
                                assert old_note is not None and new_note is not None
                                sup_old = MemoryNote(
                                    note_id=old_note.note_id,
                                    kind=old_note.kind,
                                    status="superseded",
                                    author=old_note.author,
                                    created_at=old_note.created_at,
                                    related_sources=old_note.related_sources,
                                    tags=old_note.tags,
                                    text=old_note.text,
                                    file_path=old_note.file_path,
                                    tokens=old_note.tokens,
                                    scope=old_note.scope,
                                    project=old_note.project,
                                    agent=old_note.agent,
                                    pinned=False,
                                    importance=old_note.importance,
                                    updated_at=now_iso,
                                    valid_from=old_note.valid_from or old_note.created_at,
                                    valid_until=now_iso,
                                    expires_at=old_note.expires_at,
                                    supersedes=old_note.supersedes,
                                    superseded_by=new_note.note_id,
                                    consolidated_into=old_note.consolidated_into,
                                    why=(
                                        f"{old_note.why} | superseded: {clean_reason}".strip(" |")
                                        if clean_reason
                                        else old_note.why
                                    ),
                                    triggers=old_note.triggers,
                                    entities=old_note.entities,
                                    access_count=old_note.access_count,
                                    last_accessed_at=old_note.last_accessed_at,
                                    trust_tier=old_note.trust_tier,
                                    rejected_options=old_note.rejected_options,
                                    extra_fm=old_note.extra_fm,
                                    proof_count=old_note.proof_count,
                                    proof_refs=old_note.proof_refs,
                                    evolution=old_note.evolution,
                                    occurred_start=old_note.occurred_start,
                                    occurred_end=old_note.occurred_end,
                                )
                                upd_new = MemoryNote(
                                    note_id=new_note.note_id,
                                    kind=new_note.kind,
                                    status="active",
                                    author=new_note.author,
                                    created_at=new_note.created_at,
                                    related_sources=new_note.related_sources,
                                    tags=new_note.tags,
                                    text=new_note.text,
                                    file_path=new_note.file_path,
                                    tokens=new_note.tokens,
                                    scope=new_note.scope,
                                    project=new_note.project,
                                    agent=new_note.agent,
                                    pinned=new_note.pinned,
                                    importance=new_note.importance,
                                    updated_at=now_iso,
                                    valid_from=new_note.valid_from or new_note.created_at,
                                    valid_until=new_note.valid_until,
                                    expires_at=new_note.expires_at,
                                    supersedes=old_note.note_id,
                                    superseded_by=new_note.superseded_by,
                                    consolidated_into=new_note.consolidated_into,
                                    why=new_note.why,
                                    triggers=new_note.triggers,
                                    entities=new_note.entities,
                                    access_count=new_note.access_count,
                                    last_accessed_at=new_note.last_accessed_at,
                                    trust_tier=max(new_note.trust_tier, TRUST_TIER_CONFIRMED),
                                    rejected_options=new_note.rejected_options,
                                    extra_fm=new_note.extra_fm,
                                    proof_count=new_note.proof_count,
                                    proof_refs=new_note.proof_refs,
                                    evolution=_append_evolution(
                                        new_note.evolution or old_note.evolution,
                                        old_id=old_note.note_id,
                                        old_text=old_note.text,
                                        date_iso=now_iso,
                                        scrub_fn=self._scrub,
                                    ),
                                    occurred_start=new_note.occurred_start,
                                    occurred_end=new_note.occurred_end,
                                )
                                old_m = self._write_note_file(sup_old)
                                new_m = self._write_note_file(upd_new)
                                self._upsert_sql_row(con, sup_old, old_m)
                                self._upsert_sql_row(con, upd_new, new_m)
                                notes_map[sup_old.note_id] = sup_old
                                notes_map[upd_new.note_id] = upd_new
                            else:  # discard_new
                                if new_note is None or not new_note.file_path.is_file():
                                    raise ValueError(f"New note not found for conflict discard_new: {new_id}")
                                why_arc = (
                                    f"{new_note.why} | conflict_discarded: {clean_reason or 'manual'}".strip(" |")
                                )
                                arc_new = MemoryNote(
                                    note_id=new_note.note_id,
                                    kind=new_note.kind,
                                    status="archived",
                                    author=new_note.author,
                                    created_at=new_note.created_at,
                                    related_sources=new_note.related_sources,
                                    tags=new_note.tags,
                                    text=new_note.text,
                                    file_path=new_note.file_path,
                                    tokens=new_note.tokens,
                                    scope=new_note.scope,
                                    project=new_note.project,
                                    agent=new_note.agent,
                                    pinned=False,
                                    importance=new_note.importance,
                                    updated_at=now_iso,
                                    valid_from=new_note.valid_from or new_note.created_at,
                                    valid_until=now_iso,
                                    expires_at=new_note.expires_at,
                                    supersedes=new_note.supersedes,
                                    superseded_by=new_note.superseded_by,
                                    consolidated_into=new_note.consolidated_into,
                                    why=why_arc,
                                    triggers=new_note.triggers,
                                    entities=new_note.entities,
                                    access_count=new_note.access_count,
                                    last_accessed_at=new_note.last_accessed_at,
                                    trust_tier=new_note.trust_tier,
                                    rejected_options=new_note.rejected_options,
                                    extra_fm=new_note.extra_fm,
                                    proof_count=new_note.proof_count,
                                    proof_refs=new_note.proof_refs,
                                    evolution=new_note.evolution,
                                    occurred_start=new_note.occurred_start,
                                    occurred_end=new_note.occurred_end,
                                )
                                new_m = self._write_note_file(arc_new)
                                self._upsert_sql_row(con, arc_new, new_m)
                                notes_map[arc_new.note_id] = arc_new
                            self._commit(con)
                        except Exception:
                            self._rollback(con)
                            if dec == "replace":
                                rb_guard.rollback()
                            raise

                        self._notes_by_id = notes_map
                        self._cached_sig = self._compute_disk_signature()[0]
                        if not self.flat_layout:
                            self._write_core_file_locked(list(notes_map.values()))

                    rec["status"] = "resolved"
                    rec["decision"] = dec
                    rec["resolved_at"] = now_iso
                    rec["resolution_reason"] = clean_reason or dec
                    records[idx] = rec
                    try:
                        self._save_conflicts_unlocked(records)
                    except Exception:
                        if dec == "replace":
                            rb_guard.rollback()
                            self._notes_by_id = {}
                            self._cached_sig = ""
                        raise
                    if dec == "replace":
                        rb_guard.commit()
                    return {
                        "resolved": True,
                        "conflict_id": cid,
                        "decision": dec,
                        "new_id": new_id,
                        "old_id": old_id,
                        "resolved_at": now_iso,
                    }

    def save(
        self,
        text: str,
        *,
        kind: str | None = None,
        scope: str | None = None,
        project: str = "",
        project_path: str = "",
        agent: str = "",
        related_sources: Sequence[str] | None = None,
        tags: Sequence[str] | None = None,
        triggers: Sequence[str] | None = None,
        entities: Sequence[str] | None = None,
        why: str = "",
        author: str = "agent",
        pinned: bool | None = None,
        importance: float | None = None,
        expires_at: str = "",
        occurred_start: str = "",
        occurred_end: str = "",
        note_id: str = "",
        supersedes: str = "",
        auto_merge: bool = True,
        auto_supersede: bool = False,
        guard_pinned_auto_supersede: bool = False,
        trust_tier: int | None = None,
        extra_fm: dict[str, Any] | None = None,
        rejected_options: Sequence[str] | None = None,
        session_id: str = "",
        can_access_fn: Callable[[MemoryNote], bool] | None = None,
        can_write_sources_fn: Callable[[Sequence[str]], bool] | None = None,
    ) -> tuple[MemoryNote, dict[str, Any]]:
        """Create, update, merge, or supersede a memory note with WAL SQLite sync."""
        clean_text = self._scrub((text or "").strip())
        if not clean_text:
            raise ValueError("Memory text must not be empty")

        clean_why = self._scrub((why or "").strip())
        clean_triggers = _clean_str_list([self._scrub(str(x)) for x in (triggers or ())], limit=20)
        clean_entities = _clean_str_list([self._scrub(str(x)) for x in (entities or ())], limit=16)
        clean_tags = _clean_str_list([self._scrub(str(x)) for x in (tags or ())], limit=16, tag_mode=True)
        clean_rejected = _clean_str_list([self._scrub(str(x)) for x in (rejected_options or ())], limit=10)

        norm_srcs: list[str] = []
        for s in (related_sources or ()):
            s_str = self._scrub(str(s).strip())
            if s_str:
                norm_srcs.append(self.cfg.normalize_memory_ref(s_str) if self.cfg is not None else s_str)

        exp_str = (expires_at or "").strip()
        if exp_str:
            parsed_exp = parse_iso_shanghai(exp_str)
            if parsed_exp is None:
                raise ValueError(f"Invalid ISO-8601 expires_at timestamp: '{expires_at}'")
            exp_str = iso_shanghai(parsed_exp)
        occ_start_str = coerce_occurred_iso(occurred_start, role="start", strict=True) if (occurred_start or "").strip() else ""
        occ_end_str = coerce_occurred_iso(occurred_end, role="end", strict=True) if (occurred_end or "").strip() else ""
        if occ_start_str and occ_end_str:
            if parse_temporal_bound(occ_end_str, role="end") < parse_temporal_bound(occ_start_str, role="start"):
                raise ValueError(f"occurred_end ('{occurred_end}') must be >= occurred_start ('{occurred_start}')")

        default_kind = "insight" if self.flat_layout else "fact"
        k_norm = (kind or default_kind).strip().lower()
        if k_norm not in VALID_MEMORY_KINDS:
            raise ValueError(f"Unsupported memory kind '{kind}'; choose from {sorted(VALID_MEMORY_KINDS)}")

        if self.flat_layout:
            sc_norm = "vault"
            proj_norm = ""
            agent_norm = ""
        else:
            sc_norm = (scope or ("global" if k_norm in CORE_MEMORY_KINDS else ("project" if project else "global"))).strip().lower()
            if sc_norm not in VALID_MEMORY_SCOPES or sc_norm == "vault":
                raise ValueError(f"Unsupported global memory scope '{scope}'; choose from global, project, agent")
            proj_norm = self._scrub(project.strip()) if sc_norm == "project" else ""
            if sc_norm == "project" and not proj_norm:
                sc_norm = "global"
            agent_norm = self._scrub((agent or author or "").strip()) if sc_norm == "agent" else ""

        eff_tier = _normalize_trust_tier(trust_tier, default=TRUST_TIER_CONFIRMED)
        eff_pinned = (
            bool(pinned)
            if pinned is not None
            else ((not self.flat_layout) and (k_norm in CORE_MEMORY_KINDS))
        )
        if eff_tier < TRUST_TIER_CONFIRMED:
            eff_pinned = False

        eff_imp = _clamp_importance(
            importance,
            default=DEFAULT_IMPORTANCE_BY_KIND.get(k_norm, 0.7),
        )
        eff_extra_fm = {
            str(k).strip().lower(): v
            for k, v in (extra_fm or {}).items()
            if str(k).strip().lower() not in _STANDARD_FRONTMATTER_KEYS
        }
        now_utc = _utc_now()
        now_iso = _iso_utc(now_utc)
        author_clean = self._scrub((author or "agent").strip())[:64] or "agent"

        if not note_id and can_write_sources_fn is not None and not can_write_sources_fn(norm_srcs):
            raise PermissionError("Access denied for target related_sources")

        self.root_dir.mkdir(parents=True, exist_ok=True)
        with file_lock(self._lock_path, blocking=True):
            with self._lock:
                con, notes_map = self._sync_locked()
                with closing(con):
                    # 1. Explicit in-place update by note_id
                    if note_id:
                        target = notes_map.get(note_id)
                        if target is None or not target.file_path.is_file():
                            raise ValueError(f"Memory note not found: {note_id}")
                        if can_access_fn is not None and not can_access_fn(target):
                            raise ValueError(f"Memory note not found: {note_id}")
                        if eff_tier < target.trust_tier:
                            raise PermissionError(
                                f"Cannot modify trust_tier={target.trust_tier} memory with trust_tier={eff_tier}"
                            )
                        u_kind = kind.strip().lower() if kind else target.kind
                        if u_kind not in VALID_MEMORY_KINDS:
                            raise ValueError(f"Unsupported memory kind '{kind}'")
                        u_tier = max(target.trust_tier, eff_tier)
                        u_triggers = tuple(clean_triggers) if triggers is not None else target.triggers
                        u_entities = tuple(clean_entities) if entities is not None else target.entities
                        u_tags = tuple(clean_tags) if tags is not None else target.tags
                        u_rejected = tuple(clean_rejected) if rejected_options is not None else target.rejected_options
                        u_srcs = tuple(norm_srcs) if related_sources is not None else target.related_sources
                        if can_write_sources_fn is not None and not can_write_sources_fn(u_srcs):
                            raise PermissionError("Access denied for target related_sources")
                        u_why = clean_why if why else target.why
                        u_pinned = (bool(pinned) if pinned is not None else target.pinned) if u_tier >= TRUST_TIER_CONFIRMED else False
                        u_imp = _clamp_importance(importance, default=target.importance) if importance is not None else target.importance
                        u_exp = exp_str if expires_at else target.expires_at
                        u_occ_s = occ_start_str if (occurred_start or "").strip() else target.occurred_start
                        u_occ_e = occ_end_str if (occurred_end or "").strip() else target.occurred_end
                        if u_occ_s and u_occ_e:
                            if parse_temporal_bound(u_occ_e, role="end") < parse_temporal_bound(u_occ_s, role="start"):
                                raise ValueError(f"occurred_end ('{u_occ_e}') must be >= occurred_start ('{u_occ_s}')")
                        u_extra = {**(target.extra_fm or {}), **eff_extra_fm}
                        u_evo = (
                            _append_evolution(
                                target.evolution,
                                old_id=target.note_id,
                                old_text=target.text,
                                date_iso=now_iso,
                                scrub_fn=self._scrub,
                            )
                            if clean_text != target.text
                            else target.evolution
                        )

                        updated_note = MemoryNote(
                            note_id=target.note_id,
                            kind=u_kind,
                            status=target.status,
                            author=target.author,
                            created_at=target.created_at,
                            related_sources=u_srcs,
                            tags=u_tags,
                            text=clean_text,
                            file_path=target.file_path,
                            tokens=self._note_token_set(
                                text=clean_text,
                                why=u_why,
                                triggers=u_triggers,
                                entities=u_entities,
                                tags=u_tags,
                                related_sources=u_srcs,
                                rejected_options=u_rejected,
                            ),
                            scope=target.scope,
                            project=target.project,
                            agent=target.agent,
                            pinned=u_pinned,
                            importance=u_imp,
                            updated_at=now_iso,
                            valid_from=target.valid_from or target.created_at,
                            valid_until=target.valid_until,
                            expires_at=u_exp,
                            supersedes=target.supersedes,
                            superseded_by=target.superseded_by,
                            consolidated_into=target.consolidated_into,
                            why=u_why,
                            triggers=u_triggers,
                            entities=u_entities,
                            access_count=target.access_count,
                            last_accessed_at=target.last_accessed_at,
                            trust_tier=u_tier,
                            rejected_options=u_rejected,
                            extra_fm=u_extra,
                            proof_count=target.proof_count,
                            proof_refs=target.proof_refs,
                            evolution=u_evo,
                            occurred_start=u_occ_s,
                            occurred_end=u_occ_e,
                        )
                        mtime_ns = self._write_note_file(updated_note)
                        self._begin_immediate(con)
                        try:
                            self._upsert_sql_row(con, updated_note, mtime_ns)
                            new_sig = self._compute_disk_signature()[0]
                            con.execute(
                                "INSERT OR REPLACE INTO meta(key, value) VALUES('last_sync_sig', ?)",
                                (new_sig,),
                            )
                            self._commit(con)
                        except Exception:
                            self._rollback(con)
                            raise
                        notes_map[updated_note.note_id] = updated_note
                        self._notes_by_id = notes_map
                        self._cached_sig = new_sig
                        if not self.flat_layout:
                            if updated_note.scope == "project" and updated_note.project:
                                self._touch_project_unlocked(
                                    updated_note.project,
                                    project_path=project_path,
                                    now_iso=now_iso,
                                    reactivate=True,
                                    reactivate_archived=True,
                                )
                            self._write_core_file_locked(list(notes_map.values()))
                        return updated_note, {"action": "updated", "similar_existing": []}

                    # 2. Validate supersedes target if provided
                    old_target: MemoryNote | None = None
                    if supersedes:
                        old_target = notes_map.get(supersedes)
                        if old_target is None or not old_target.file_path.is_file():
                            raise ValueError(f"Superseded memory note not found: {supersedes}")
                        if can_access_fn is not None and not can_access_fn(old_target):
                            raise ValueError(f"Memory note not found: {supersedes}")
                        if old_target.status != "active":
                            raise ValueError(f"Cannot supersede non-active memory note: {supersedes}")
                        if eff_tier < old_target.trust_tier:
                            raise PermissionError(
                                f"Cannot supersede trust_tier={old_target.trust_tier} memory with trust_tier={eff_tier}"
                            )

                    toks = self._note_token_set(
                        text=clean_text,
                        why=clean_why,
                        triggers=clean_triggers,
                        entities=clean_entities,
                        tags=clean_tags,
                        related_sources=norm_srcs,
                        rejected_options=clean_rejected,
                    )

                    # 3. Auto-dedup, relation classification & conflict detection for brand-new notes
                    similar_existing: list[dict[str, Any]] = []
                    auto_superseded_meta: dict[str, str] = {}
                    blocked_reasons: dict[str, str] = {}
                    if old_target is None:
                        merge_target, similar_existing = self._find_dedup_and_conflicts(
                            con=con,
                            notes_map=notes_map,
                            text=clean_text,
                            tokens=toks,
                            kind=k_norm,
                            scope=sc_norm,
                            project=proj_norm,
                            agent=agent_norm,
                            entities=clean_entities,
                            related_sources=norm_srcs,
                            can_access_fn=can_access_fn,
                        )
                        if merge_target is not None and can_access_fn is not None and not can_access_fn(merge_target):
                            merge_target = None
                        if merge_target is not None and can_write_sources_fn is not None and not can_write_sources_fn(merge_target.related_sources):
                            merge_target = None
                        if merge_target is not None and auto_merge and eff_tier >= merge_target.trust_tier:
                            m_tier = max(merge_target.trust_tier, eff_tier)
                            merged_triggers = tuple(_clean_str_list([*merge_target.triggers, *clean_triggers], limit=20))
                            merged_entities = tuple(_clean_str_list([*merge_target.entities, *clean_entities], limit=16))
                            merged_tags = tuple(_clean_str_list([*merge_target.tags, *clean_tags], limit=16, tag_mode=True))
                            merged_rejected = tuple(_clean_str_list([*merge_target.rejected_options, *clean_rejected], limit=10))
                            merged_text = clean_text if len(clean_text) > len(merge_target.text) else merge_target.text
                            merged_why = clean_why or merge_target.why
                            m_pinned = (merge_target.pinned or bool(pinned)) if m_tier >= TRUST_TIER_CONFIRMED else False
                            m_extra = {**(merge_target.extra_fm or {}), **eff_extra_fm}
                            m_refs, m_cnt = _merge_proof(
                                merge_target.proof_refs,
                                merge_target.proof_count,
                                _build_proof_ref(author_clean, session_id=session_id),
                                legacy_seed_ref=_build_proof_ref(
                                    merge_target.author,
                                    day=(merge_target.created_at or now_iso)[:10],
                                ),
                            )
                            m_evo = (
                                _append_evolution(
                                    merge_target.evolution,
                                    old_id=merge_target.note_id,
                                    old_text=merge_target.text,
                                    date_iso=now_iso,
                                    scrub_fn=self._scrub,
                                )
                                if merged_text != merge_target.text
                                else merge_target.evolution
                            )
                            m_occ_s, m_occ_e = (
                                merge_occurred_spans([
                                    merge_target,
                                    type("_Occ", (), {"occurred_start": occ_start_str, "occurred_end": occ_end_str})(),
                                ])
                                if (occ_start_str or occ_end_str)
                                else (merge_target.occurred_start, merge_target.occurred_end)
                            )
                            merged_note = MemoryNote(
                                note_id=merge_target.note_id,
                                kind=merge_target.kind,
                                status="active",
                                author=merge_target.author,
                                created_at=merge_target.created_at,
                                related_sources=merge_target.related_sources,
                                tags=merged_tags,
                                text=merged_text,
                                file_path=merge_target.file_path,
                                tokens=self._note_token_set(
                                    text=merged_text,
                                    why=merged_why,
                                    triggers=merged_triggers,
                                    entities=merged_entities,
                                    tags=merged_tags,
                                    related_sources=merge_target.related_sources,
                                    rejected_options=merged_rejected,
                                ),
                                scope=merge_target.scope,
                                project=merge_target.project,
                                agent=merge_target.agent,
                                pinned=m_pinned,
                                importance=max(merge_target.importance, eff_imp),
                                updated_at=now_iso,
                                valid_from=merge_target.valid_from or merge_target.created_at,
                                valid_until="",
                                expires_at=exp_str or merge_target.expires_at,
                                supersedes=merge_target.supersedes,
                                superseded_by=merge_target.superseded_by,
                                consolidated_into=merge_target.consolidated_into,
                                why=merged_why,
                                triggers=merged_triggers,
                                entities=merged_entities,
                                access_count=merge_target.access_count,
                                last_accessed_at=merge_target.last_accessed_at,
                                trust_tier=m_tier,
                                rejected_options=merged_rejected,
                                extra_fm=m_extra,
                                proof_count=m_cnt,
                                proof_refs=m_refs,
                                evolution=m_evo,
                                occurred_start=m_occ_s,
                                occurred_end=m_occ_e,
                            )
                            mtime_ns = self._write_note_file(merged_note)
                            self._begin_immediate(con)
                            try:
                                self._upsert_sql_row(con, merged_note, mtime_ns)
                                new_sig = self._compute_disk_signature()[0]
                                con.execute(
                                    "INSERT OR REPLACE INTO meta(key, value) VALUES('last_sync_sig', ?)",
                                    (new_sig,),
                                )
                                self._commit(con)
                            except Exception:
                                self._rollback(con)
                                raise
                            notes_map[merged_note.note_id] = merged_note
                            self._notes_by_id = notes_map
                            self._cached_sig = new_sig
                            if not self.flat_layout:
                                if merged_note.scope == "project" and merged_note.project:
                                    self._touch_project_unlocked(
                                        merged_note.project,
                                        project_path=project_path,
                                        now_iso=now_iso,
                                        reactivate=True,
                                        reactivate_archived=True,
                                    )
                                self._write_core_file_locked(list(notes_map.values()))
                            rem_sim = [s for s in similar_existing if s.get("id") != merged_note.note_id]
                            merge_meta: dict[str, Any] = {"action": "merged", "similar_existing": rem_sim}
                            if rem_sim:
                                cids = self._record_conflicts_unlocked(
                                    new_note=merged_note,
                                    similar_existing=rem_sim,
                                    now_utc=now_utc,
                                )
                                if cids:
                                    merge_meta["conflict_ids"] = cids
                            return merged_note, merge_meta

                        if merge_target is not None:
                            if all(s.get("id") != merge_target.note_id for s in similar_existing):
                                similar_existing = [self._merge_skipped_conflict_entry(merge_target), *similar_existing][:4]

                        if auto_supersede and similar_existing:
                            sel_old, sel_info, blocked_reasons = self._select_auto_supersede_candidate(
                                similar_existing=similar_existing,
                                notes_map=notes_map,
                                eff_tier=eff_tier,
                                author_clean=author_clean,
                                from_inbox=False,
                                guard_pinned=guard_pinned_auto_supersede,
                            )
                            if sel_old is not None and (can_access_fn is None or can_access_fn(sel_old)):
                                old_target = sel_old
                                supersedes = sel_old.note_id
                                auto_superseded_meta = {
                                    "auto_superseded_id": sel_old.note_id,
                                    "auto_supersede_reason": str((sel_info or {}).get("reason") or ""),
                                }

                    # 4. Create new Markdown note
                    ts_slug = slug_shanghai(now_utc)
                    digest = hashlib.sha256(f"{ts_slug}:{author_clean}:{sc_norm}:{proj_norm}:{clean_text}".encode("utf-8")).hexdigest()[:6]
                    new_id = f"mem-{ts_slug}-{digest}"
                    target_dir = self._target_dir_for(sc_norm, proj_norm, agent_norm)
                    out_path = target_dir / f"{new_id}.md"
                    while out_path.exists():
                        digest = hashlib.sha256(f"{new_id}:{os.urandom(4).hex()}".encode("utf-8")).hexdigest()[:6]
                        new_id = f"mem-{ts_slug}-{digest}"
                        out_path = target_dir / f"{new_id}.md"

                    init_refs = (
                        (_build_proof_ref(author_clean, session_id=session_id),)
                        if _env_flag_enabled("WCTX_MEMORY_PROOF_COUNT", True)
                        else ()
                    )
                    init_evo = (
                        _append_evolution(
                            old_target.evolution,
                            old_id=old_target.note_id,
                            old_text=old_target.text,
                            date_iso=now_iso,
                            scrub_fn=self._scrub,
                        )
                        if old_target is not None
                        else ()
                    )
                    new_note = MemoryNote(
                        note_id=new_id,
                        kind=k_norm,
                        status="active",
                        author=author_clean,
                        created_at=now_iso,
                        related_sources=tuple(norm_srcs),
                        tags=tuple(clean_tags),
                        text=clean_text,
                        file_path=out_path,
                        tokens=toks,
                        scope=sc_norm,
                        project=proj_norm,
                        agent=agent_norm,
                        pinned=eff_pinned,
                        importance=eff_imp,
                        updated_at=now_iso,
                        valid_from=now_iso,
                        valid_until="",
                        expires_at=exp_str,
                        supersedes=supersedes,
                        superseded_by="",
                        consolidated_into="",
                        why=clean_why,
                        triggers=tuple(clean_triggers),
                        entities=tuple(clean_entities),
                        trust_tier=eff_tier,
                        rejected_options=tuple(clean_rejected),
                        extra_fm=eff_extra_fm,
                        proof_count=1,
                        proof_refs=init_refs,
                        evolution=init_evo,
                        occurred_start=occ_start_str,
                        occurred_end=occ_end_str,
                    )
                    rb_guard = _FileRollbackGuard() if old_target is not None else None
                    if rb_guard is not None:
                        assert old_target is not None
                        rb_guard.track_created(out_path)
                        rb_guard.snapshot(old_target.file_path)
                        rb_guard.snapshot(self._conflicts_path)
                    mtime_ns = self._write_note_file(new_note)

                    action = "created"
                    self._begin_immediate(con)
                    try:
                        self._upsert_sql_row(con, new_note, mtime_ns)
                        notes_map[new_note.note_id] = new_note
                        if old_target is not None:
                            sup_old = MemoryNote(
                                note_id=old_target.note_id,
                                kind=old_target.kind,
                                status="superseded",
                                author=old_target.author,
                                created_at=old_target.created_at,
                                related_sources=old_target.related_sources,
                                tags=old_target.tags,
                                text=old_target.text,
                                file_path=old_target.file_path,
                                tokens=old_target.tokens,
                                scope=old_target.scope,
                                project=old_target.project,
                                agent=old_target.agent,
                                pinned=False,
                                importance=old_target.importance,
                                updated_at=now_iso,
                                valid_from=old_target.valid_from or old_target.created_at,
                                valid_until=now_iso,
                                expires_at=old_target.expires_at,
                                supersedes=old_target.supersedes,
                                superseded_by=new_note.note_id,
                                consolidated_into=old_target.consolidated_into,
                                why=old_target.why,
                                triggers=old_target.triggers,
                                entities=old_target.entities,
                                access_count=old_target.access_count,
                                last_accessed_at=old_target.last_accessed_at,
                                trust_tier=old_target.trust_tier,
                                rejected_options=old_target.rejected_options,
                                extra_fm=old_target.extra_fm,
                                proof_count=old_target.proof_count,
                                proof_refs=old_target.proof_refs,
                                evolution=old_target.evolution,
                                occurred_start=old_target.occurred_start,
                                occurred_end=old_target.occurred_end,
                            )
                            old_mtime = self._write_note_file(sup_old)
                            self._upsert_sql_row(con, sup_old, old_mtime)
                            notes_map[sup_old.note_id] = sup_old
                            action = "superseded"
                        new_sig = self._compute_disk_signature()[0]
                        con.execute(
                            "INSERT OR REPLACE INTO meta(key, value) VALUES('last_sync_sig', ?)",
                            (new_sig,),
                        )
                        self._commit(con)
                        if rb_guard is not None:
                            rb_guard.commit()
                    except Exception:
                        self._rollback(con)
                        if rb_guard is not None:
                            rb_guard.rollback()
                        raise

                    self._notes_by_id = notes_map
                    self._cached_sig = new_sig
                    conflict_ids: list[str] = []
                    if old_target is None and similar_existing:
                        conflict_ids = self._record_conflicts_unlocked(
                            new_note=new_note,
                            similar_existing=similar_existing,
                            now_utc=now_utc,
                            blocked_reasons=blocked_reasons,
                        )
                    if not self.flat_layout:
                        if new_note.scope == "project" and new_note.project:
                            self._touch_project_unlocked(
                                new_note.project,
                                project_path=project_path,
                                now_iso=now_iso,
                                reactivate=True,
                                reactivate_archived=True,
                            )
                        self._write_core_file_locked(list(notes_map.values()))
                    res_meta: dict[str, Any] = {
                        "action": action,
                        "similar_existing": similar_existing,
                    }
                    if auto_superseded_meta:
                        res_meta.update(auto_superseded_meta)
                    if conflict_ids:
                        res_meta["conflict_ids"] = conflict_ids
                    if blocked_reasons:
                        res_meta["blocked_reasons"] = blocked_reasons
                    return new_note, res_meta

    def update_status(
        self,
        note_id: str,
        new_status: str,
        *,
        consolidated_into: str = "",
        superseded_by: str = "",
        reason: str = "",
        caller_trust_tier: int | None = None,
        expected_file_hash: str | None = None,
        can_access_fn: Callable[[MemoryNote], bool] | None = None,
    ) -> bool:
        if new_status not in VALID_MEMORY_STATUSES:
            raise ValueError(f"Invalid status: {new_status}")
        if not self.root_dir.exists():
            return False
        now_iso = _iso_utc()
        with file_lock(self._lock_path, blocking=True):
            with self._lock:
                con, notes_map = self._sync_locked()
                with closing(con):
                    target = notes_map.get(note_id)
                    if target is None or not target.file_path.is_file():
                        return False
                    if can_access_fn is not None and not can_access_fn(target):
                        return False
                    if caller_trust_tier is not None and _normalize_trust_tier(caller_trust_tier) < target.trust_tier:
                        raise PermissionError(
                            f"Cannot change status of trust_tier={target.trust_tier} memory with caller_trust_tier={caller_trust_tier}"
                        )
                    if expected_file_hash and note_file_sha256(target.file_path) != expected_file_hash:
                        raise MemoryCASConflictError(
                            f"Memory note '{note_id}' changed on disk before status update"
                        )
                    why_new = target.why
                    if reason:
                        clean_r = self._scrub(reason.strip())
                        why_new = f"{target.why} | {new_status}: {clean_r}".strip(" |") if target.why else f"{new_status}: {clean_r}"
                    upd = MemoryNote(
                        note_id=target.note_id,
                        kind=target.kind,
                        status=new_status,
                        author=target.author,
                        created_at=target.created_at,
                        related_sources=target.related_sources,
                        tags=target.tags,
                        text=target.text,
                        file_path=target.file_path,
                        tokens=target.tokens,
                        scope=target.scope,
                        project=target.project,
                        agent=target.agent,
                        pinned=False if new_status != "active" else target.pinned,
                        importance=target.importance,
                        updated_at=now_iso,
                        valid_from=target.valid_from or target.created_at,
                        valid_until=(
                            (target.valid_until or now_iso)
                            if new_status in {"superseded", "consolidated", "archived"}
                            else ("" if new_status == "active" else target.valid_until)
                        ),
                        expires_at=target.expires_at,
                        supersedes=target.supersedes,
                        superseded_by=superseded_by or target.superseded_by,
                        consolidated_into=consolidated_into or target.consolidated_into,
                        why=why_new,
                        triggers=target.triggers,
                        entities=target.entities,
                        access_count=target.access_count,
                        last_accessed_at=target.last_accessed_at,
                        trust_tier=target.trust_tier,
                        rejected_options=target.rejected_options,
                        extra_fm=target.extra_fm,
                        proof_count=target.proof_count,
                        proof_refs=target.proof_refs,
                        evolution=target.evolution,
                        occurred_start=target.occurred_start,
                        occurred_end=target.occurred_end,
                    )
                    mtime_ns = self._write_note_file(upd)
                    self._begin_immediate(con)
                    try:
                        self._upsert_sql_row(con, upd, mtime_ns)
                        new_sig = self._compute_disk_signature()[0]
                        con.execute(
                            "INSERT OR REPLACE INTO meta(key, value) VALUES('last_sync_sig', ?)",
                            (new_sig,),
                        )
                        self._commit(con)
                    except Exception:
                        self._rollback(con)
                        raise
                    notes_map[upd.note_id] = upd
                    self._notes_by_id = notes_map
                    self._cached_sig = new_sig
                    if not self.flat_layout:
                        self._write_core_file_locked(list(notes_map.values()))
                    return True

    def update_note(
        self,
        note_id: str,
        *,
        text: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        scope: str | None = None,
        project: str | None = None,
        related_sources: Sequence[str] | None = None,
        tags: Sequence[str] | None = None,
        triggers: Sequence[str] | None = None,
        entities: Sequence[str] | None = None,
        why: str | None = None,
        pinned: bool | None = None,
        importance: float | None = None,
        expires_at: str | None = None,
        occurred_start: str | None = None,
        occurred_end: str | None = None,
        trust_tier: int | None = None,
        caller_trust_tier: int | None = None,
        extra_fm: dict[str, Any] | None = None,
        rejected_options: Sequence[str] | None = None,
        expected_file_hash: str | None = None,
    ) -> MemoryNote | None:
        if not self.root_dir.exists():
            return None
        now_iso = _iso_utc()
        with file_lock(self._lock_path, blocking=True):
            with self._lock:
                con, notes_map = self._sync_locked()
                with closing(con):
                    target = notes_map.get(note_id)
                    if target is None or not target.file_path.is_file():
                        return None
                    if expected_file_hash and note_file_sha256(target.file_path) != expected_file_hash:
                        raise MemoryCASConflictError(
                            f"Memory note '{note_id}' changed on disk before update"
                        )
                    eff_caller_tier = _normalize_trust_tier(
                        caller_trust_tier if caller_trust_tier is not None else trust_tier,
                        default=target.trust_tier,
                    )
                    if eff_caller_tier < target.trust_tier:
                        raise PermissionError(
                            f"Cannot update trust_tier={target.trust_tier} memory with trust_tier={eff_caller_tier}"
                        )
                    new_tier = max(target.trust_tier, _normalize_trust_tier(trust_tier, default=target.trust_tier))
                    new_text = self._scrub(text.strip()) if text is not None else target.text
                    if not new_text:
                        raise ValueError("Memory text must not be empty")
                    new_kind = kind.strip().lower() if kind is not None else target.kind
                    if new_kind not in VALID_MEMORY_KINDS:
                        raise ValueError(f"Unsupported memory kind '{kind}'")
                    new_status = status.strip().lower() if status is not None else target.status
                    if new_status not in VALID_MEMORY_STATUSES:
                        raise ValueError(f"Invalid status: {status}")

                    new_scope = target.scope if self.flat_layout else ((scope or target.scope).strip().lower())
                    if new_scope not in VALID_MEMORY_SCOPES:
                        raise ValueError(f"Invalid scope: {scope}")
                    new_project = target.project if project is None else self._scrub(project.strip())
                    if new_scope != "project":
                        new_project = ""

                    if related_sources is not None:
                        final_srcs = tuple(
                            (
                                self.cfg.normalize_memory_ref(self._scrub(str(s).strip()))
                                if self.cfg is not None
                                else self._scrub(str(s).strip())
                            )
                            for s in related_sources
                            if str(s).strip()
                        )
                    else:
                        final_srcs = target.related_sources

                    final_tags = tuple(_clean_str_list([self._scrub(str(x)) for x in tags], limit=16, tag_mode=True)) if tags is not None else target.tags
                    final_triggers = tuple(_clean_str_list([self._scrub(str(x)) for x in triggers], limit=20)) if triggers is not None else target.triggers
                    final_entities = tuple(_clean_str_list([self._scrub(str(x)) for x in entities], limit=16)) if entities is not None else target.entities
                    final_rejected = (
                        tuple(_clean_str_list([self._scrub(str(x)) for x in rejected_options], limit=10))
                        if rejected_options is not None
                        else target.rejected_options
                    )
                    final_why = self._scrub(why.strip()) if why is not None else target.why
                    final_pinned = (bool(pinned) if pinned is not None else target.pinned) if new_tier >= TRUST_TIER_CONFIRMED else False
                    final_imp = _clamp_importance(importance, default=target.importance) if importance is not None else target.importance
                    final_exp = expires_at.strip() if expires_at is not None else target.expires_at
                    if final_exp:
                        parsed_exp = parse_iso_shanghai(final_exp)
                        if parsed_exp is None:
                            raise ValueError(f"Invalid expires_at: {expires_at}")
                        final_exp = iso_shanghai(parsed_exp)
                    final_occ_s = (
                        coerce_occurred_iso(occurred_start, role="start", strict=True)
                        if occurred_start is not None
                        else target.occurred_start
                    )
                    final_occ_e = (
                        coerce_occurred_iso(occurred_end, role="end", strict=True)
                        if occurred_end is not None
                        else target.occurred_end
                    )
                    if final_occ_s and final_occ_e:
                        if parse_temporal_bound(final_occ_e, role="end") < parse_temporal_bound(final_occ_s, role="start"):
                            raise ValueError(f"occurred_end ('{final_occ_e}') must be >= occurred_start ('{final_occ_s}')")
                    final_extra = dict(target.extra_fm or {})
                    if extra_fm:
                        for k, v in extra_fm.items():
                            k_clean = str(k).strip().lower()
                            if k_clean and k_clean not in _STANDARD_FRONTMATTER_KEYS:
                                final_extra[k_clean] = v

                    new_dir = self._target_dir_for(new_scope, new_project, target.agent)
                    new_path = new_dir / target.file_path.name
                    cross_dir_move = new_path != target.file_path

                    u_evo = (
                        _append_evolution(
                            target.evolution,
                            old_id=target.note_id,
                            old_text=target.text,
                            date_iso=now_iso,
                            scrub_fn=self._scrub,
                        )
                        if new_text != target.text
                        else target.evolution
                    )
                    eff_vu = (
                        (target.valid_until or now_iso)
                        if new_status in {"superseded", "consolidated", "archived"}
                        else ("" if new_status == "active" else target.valid_until)
                    )
                    upd = MemoryNote(
                        note_id=target.note_id,
                        kind=new_kind,
                        status=new_status,
                        author=target.author,
                        created_at=target.created_at,
                        related_sources=final_srcs,
                        tags=final_tags,
                        text=new_text,
                        file_path=new_path,
                        tokens=self._note_token_set(
                            text=new_text,
                            why=final_why,
                            triggers=final_triggers,
                            entities=final_entities,
                            tags=final_tags,
                            related_sources=final_srcs,
                            rejected_options=final_rejected,
                        ),
                        scope=new_scope,
                        project=new_project,
                        agent=target.agent,
                        pinned=final_pinned,
                        importance=final_imp,
                        updated_at=now_iso,
                        valid_from=target.valid_from or target.created_at,
                        valid_until=eff_vu,
                        expires_at=final_exp,
                        supersedes=target.supersedes,
                        superseded_by=target.superseded_by,
                        consolidated_into=target.consolidated_into,
                        why=final_why,
                        triggers=final_triggers,
                        entities=final_entities,
                        access_count=target.access_count,
                        last_accessed_at=target.last_accessed_at,
                        trust_tier=new_tier,
                        rejected_options=final_rejected,
                        extra_fm=final_extra,
                        proof_count=target.proof_count,
                        proof_refs=target.proof_refs,
                        evolution=u_evo,
                        occurred_start=final_occ_s,
                        occurred_end=final_occ_e,
                    )
                    mtime_ns = self._write_note_file(upd)
                    self._begin_immediate(con)
                    try:
                        self._upsert_sql_row(con, upd, mtime_ns)
                        self._commit(con)
                    except Exception:
                        self._rollback(con)
                        if cross_dir_move:
                            try:
                                new_path.unlink(missing_ok=True)
                            except OSError:
                                pass
                        raise
                    if cross_dir_move and target.file_path.is_file():
                        try:
                            target.file_path.unlink()
                        except OSError:
                            pass
                    notes_map[upd.note_id] = upd
                    self._notes_by_id = notes_map
                    self._cached_sig = self._compute_disk_signature()[0]
                    if not self.flat_layout:
                        if upd.scope == "project" and upd.project and upd.status == "active":
                            self._touch_project_unlocked(
                                upd.project,
                                now_iso=now_iso,
                                reactivate=True,
                                reactivate_archived=False,
                            )
                        self._write_core_file_locked(list(notes_map.values()))
                    return upd

    def delete_note(self, note_id: str, *, caller_trust_tier: int | None = None) -> bool:
        if not self.root_dir.exists():
            return False
        with file_lock(self._lock_path, blocking=True):
            with self._lock:
                con, notes_map = self._sync_locked()
                with closing(con):
                    target = notes_map.get(note_id)
                    if target is None or not target.file_path.is_file():
                        return False
                    if caller_trust_tier is not None and _normalize_trust_tier(caller_trust_tier) < target.trust_tier:
                        raise PermissionError(
                            f"Cannot delete trust_tier={target.trust_tier} memory with caller_trust_tier={caller_trust_tier}"
                        )
                    try:
                        old_bytes = target.file_path.read_bytes()
                        target.file_path.unlink()
                    except OSError:
                        return False
                    self._begin_immediate(con)
                    try:
                        self._delete_sql_row(con, note_id)
                        self._commit(con)
                    except Exception:
                        self._rollback(con)
                        try:
                            _atomic_write_bytes(target.file_path, old_bytes)
                        except OSError:
                            pass
                        raise
                    notes_map.pop(note_id, None)
                    self._notes_by_id = notes_map
                    self._cached_sig = self._compute_disk_signature()[0]
                    if not self.flat_layout:
                        self._write_core_file_locked(list(notes_map.values()))
                    return True

    def merge_notes(
        self,
        *,
        source_ids: Sequence[str],
        merged_text: str,
        kind: str,
        scope: str,
        project: str = "",
        related_sources: Sequence[str] = (),
        tags: Sequence[str] = (),
        triggers: Sequence[str] = (),
        entities: Sequence[str] = (),
        why: str = "dream-consolidated",
        author: str = "dream",
        pinned: bool = False,
        trust_tier: int = TRUST_TIER_CONFIRMED,
        expected_file_hashes: dict[str, str] | None = None,
    ) -> tuple[MemoryNote, list[str]]:
        """Atomically create a consolidated note and mark all active source notes superseded."""
        clean_src_ids = list(dict.fromkeys(str(s).strip() for s in source_ids if str(s).strip()))
        if len(clean_src_ids) < 2:
            raise ValueError("merge_notes requires at least two unique source_ids")
        clean_text = self._scrub((merged_text or "").strip())
        if not clean_text:
            raise ValueError("Merged memory text must not be empty")
        k_norm = (kind or "fact").strip().lower()
        if k_norm not in VALID_MEMORY_KINDS:
            raise ValueError(f"Unsupported memory kind '{kind}'")
        eff_tier = _normalize_trust_tier(trust_tier, default=TRUST_TIER_CONFIRMED)
        now_utc = _utc_now()
        now_iso = _iso_utc(now_utc)
        self.root_dir.mkdir(parents=True, exist_ok=True)
        with file_lock(self._lock_path, blocking=True):
            with self._lock:
                con, notes_map = self._sync_locked()
                with closing(con):
                    src_notes: list[MemoryNote] = []
                    rb_guard = _FileRollbackGuard()
                    for sid in clean_src_ids:
                        sn = notes_map.get(sid)
                        if sn is None or not sn.file_path.is_file():
                            raise ValueError(f"Source note not found for merge: {sid}")
                        if sn.status != "active":
                            raise ValueError(f"Source note '{sid}' is not active (status={sn.status})")
                        if eff_tier < sn.trust_tier:
                            raise PermissionError(
                                f"Cannot merge trust_tier={sn.trust_tier} note '{sid}' with trust_tier={eff_tier}"
                            )
                        exp_h = (expected_file_hashes or {}).get(sid)
                        if exp_h and note_file_sha256(sn.file_path) != exp_h:
                            raise MemoryCASConflictError(
                                f"Source note '{sid}' changed on disk before merge"
                            )
                        rb_guard.snapshot(sn.file_path)
                        src_notes.append(sn)

                    sc_norm = "vault" if self.flat_layout else (scope or "global").strip().lower()
                    if sc_norm not in VALID_MEMORY_SCOPES:
                        raise ValueError(f"Invalid scope: {scope}")
                    proj_norm = self._scrub(project.strip()) if sc_norm == "project" else ""
                    agent_norm = src_notes[0].agent if sc_norm == "agent" else ""
                    norm_srcs = tuple(
                        (
                            self.cfg.normalize_memory_ref(self._scrub(str(s).strip()))
                            if self.cfg is not None
                            else self._scrub(str(s).strip())
                        )
                        for s in related_sources
                        if str(s).strip()
                    )
                    clean_tags = tuple(_clean_str_list([self._scrub(str(x)) for x in tags], limit=16, tag_mode=True))
                    clean_triggers = tuple(_clean_str_list([self._scrub(str(x)) for x in triggers], limit=20))
                    clean_entities = tuple(_clean_str_list([self._scrub(str(x)) for x in entities], limit=16))
                    clean_why = self._scrub((why or "dream-consolidated").strip())
                    eff_pinned = bool(pinned) if eff_tier >= TRUST_TIER_CONFIRMED else False
                    toks = self._note_token_set(
                        text=clean_text,
                        why=clean_why,
                        triggers=clean_triggers,
                        entities=clean_entities,
                        tags=clean_tags,
                        related_sources=norm_srcs,
                    )

                    ts_slug = slug_shanghai(now_utc)
                    digest = hashlib.sha256(
                        f"{ts_slug}:merge:{','.join(clean_src_ids)}:{clean_text}".encode("utf-8")
                    ).hexdigest()[:6]
                    new_id = f"mem-{ts_slug}-{digest}"
                    target_dir = self._target_dir_for(sc_norm, proj_norm, agent_norm)
                    out_path = target_dir / f"{new_id}.md"
                    while out_path.exists():
                        digest = hashlib.sha256(f"{new_id}:{os.urandom(4).hex()}".encode("utf-8")).hexdigest()[:6]
                        new_id = f"mem-{ts_slug}-{digest}"
                        out_path = target_dir / f"{new_id}.md"

                    src_sorted = sorted(
                        src_notes,
                        key=lambda sn: (sn.created_at or sn.updated_at or "", sn.note_id),
                    )
                    union_refs: list[str] = []
                    for sn in src_sorted:
                        sn_refs = list(sn.proof_refs)
                        if not sn_refs and _env_flag_enabled("WCTX_MEMORY_PROOF_COUNT", True):
                            sn_refs = [_build_proof_ref(sn.author, day=(sn.created_at or now_iso)[:10])]
                        for r in sn_refs:
                            if r and r not in union_refs and len(union_refs) < MAX_PROOF_REFS:
                                union_refs.append(r)
                    m_proof_cnt = min(
                        MAX_PROOF_REFS,
                        max(1, len(union_refs), max(sn.proof_count for sn in src_notes)),
                    )
                    m_evo: tuple[str, ...] = ()
                    for sn in src_sorted:
                        m_evo = _append_evolution(
                            m_evo,
                            old_id=sn.note_id,
                            old_text=sn.text,
                            date_iso=now_iso,
                            scrub_fn=self._scrub,
                        )
                    m_occ_s, m_occ_e = merge_occurred_spans(src_sorted)
                    new_note = MemoryNote(
                        note_id=new_id,
                        kind=k_norm,
                        status="active",
                        author=self._scrub((author or "dream").strip())[:64] or "dream",
                        created_at=now_iso,
                        related_sources=norm_srcs,
                        tags=clean_tags,
                        text=clean_text,
                        file_path=out_path,
                        tokens=toks,
                        scope=sc_norm,
                        project=proj_norm,
                        agent=agent_norm,
                        pinned=eff_pinned,
                        importance=max(sn.importance for sn in src_notes),
                        updated_at=now_iso,
                        valid_from=now_iso,
                        valid_until="",
                        why=clean_why,
                        triggers=clean_triggers,
                        entities=clean_entities,
                        trust_tier=eff_tier,
                        proof_count=m_proof_cnt,
                        proof_refs=tuple(union_refs),
                        evolution=m_evo,
                        occurred_start=m_occ_s,
                        occurred_end=m_occ_e,
                    )
                    rb_guard.track_created(out_path)
                    self._begin_immediate(con)
                    try:
                        new_mtime = self._write_note_file(new_note)
                        self._upsert_sql_row(con, new_note, new_mtime)
                        notes_map[new_note.note_id] = new_note
                        for sn in src_notes:
                            sup_sn = MemoryNote(
                                note_id=sn.note_id,
                                kind=sn.kind,
                                status="superseded",
                                author=sn.author,
                                created_at=sn.created_at,
                                related_sources=sn.related_sources,
                                tags=sn.tags,
                                text=sn.text,
                                file_path=sn.file_path,
                                tokens=sn.tokens,
                                scope=sn.scope,
                                project=sn.project,
                                agent=sn.agent,
                                pinned=False,
                                importance=sn.importance,
                                updated_at=now_iso,
                                valid_from=sn.valid_from or sn.created_at,
                                valid_until=now_iso,
                                expires_at=sn.expires_at,
                                supersedes=sn.supersedes,
                                superseded_by=new_note.note_id,
                                consolidated_into=new_note.note_id,
                                why=(
                                    f"{sn.why} | superseded: dream-merged into {new_note.note_id}".strip(" |")
                                    if sn.why
                                    else f"superseded: dream-merged into {new_note.note_id}"
                                ),
                                triggers=sn.triggers,
                                entities=sn.entities,
                                access_count=sn.access_count,
                                last_accessed_at=sn.last_accessed_at,
                                trust_tier=sn.trust_tier,
                                rejected_options=sn.rejected_options,
                                extra_fm=sn.extra_fm,
                                proof_count=sn.proof_count,
                                proof_refs=sn.proof_refs,
                                evolution=sn.evolution,
                                occurred_start=sn.occurred_start,
                                occurred_end=sn.occurred_end,
                            )
                            smtime = self._write_note_file(sup_sn)
                            self._upsert_sql_row(con, sup_sn, smtime)
                            notes_map[sup_sn.note_id] = sup_sn
                        self._commit(con)
                        rb_guard.commit()
                    except Exception:
                        self._rollback(con)
                        rb_guard.rollback()
                        raise

                    self._notes_by_id = notes_map
                    self._cached_sig = self._compute_disk_signature()[0]
                    if not self.flat_layout:
                        self._write_core_file_locked(list(notes_map.values()))
                    return new_note, clean_src_ids

    # -- Isolated .inbox/ review queue & 30-day rejected fingerprint log --- #

    @staticmethod
    def normalize_fingerprint(text: str) -> str:
        return hashlib.sha256(_norm_for_dedup(text).encode("utf-8")).hexdigest()

    def _load_rejected_records_unlocked(self, now: dt.datetime) -> list[dict[str, Any]]:
        if not self._rejected_path.is_file():
            return []
        kept: list[dict[str, Any]] = []
        try:
            raw_lines = self._rejected_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        for ln in raw_lines:
            s = ln.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            exp_dt = _parse_iso_utc(str(rec.get("expires_at") or ""))
            if exp_dt is not None and exp_dt <= now:
                continue
            if rec.get("fingerprint"):
                kept.append(rec)
        return kept

    def is_recently_rejected(
        self,
        text: str,
        *,
        ttl_days: int = 30,
        now: dt.datetime | None = None,
    ) -> bool:
        now_dt = now or _utc_now()
        fp = self.normalize_fingerprint(text)
        for rec in self._load_rejected_records_unlocked(now_dt):
            if rec.get("fingerprint") == fp:
                rej_dt = _parse_iso_utc(str(rec.get("rejected_at") or ""))
                if rej_dt is None or (now_dt - rej_dt) < dt.timedelta(days=ttl_days):
                    return True
        return False

    def _list_inbox_unlocked(self) -> list[MemoryNote]:
        if not self._inbox_dir.is_dir():
            return []
        items: list[MemoryNote] = []
        for p in sorted(self._inbox_dir.glob("*.md")):
            if p.is_file() and not p.is_symlink():
                n = self._parse_markdown_note(p)
                if n is not None:
                    n.trust_tier = TRUST_TIER_UNTRUSTED
                    n.pinned = False
                    items.append(n)
        items.sort(key=lambda x: (parse_iso_epoch(x.updated_at or x.created_at), x.note_id), reverse=True)
        return items

    def list_inbox(self) -> list[MemoryNote]:
        if not self._inbox_dir.is_dir():
            return []
        with file_lock(self._lock_path, blocking=True):
            with self._lock:
                return self._list_inbox_unlocked()

    def save_to_inbox(
        self,
        text: str,
        *,
        kind: str | None = None,
        scope: str | None = None,
        project: str = "",
        project_path: str = "",
        agent: str = "",
        related_sources: Sequence[str] | None = None,
        tags: Sequence[str] | None = None,
        triggers: Sequence[str] | None = None,
        entities: Sequence[str] | None = None,
        why: str = "",
        author: str = "harvester",
        importance: float | None = None,
        expires_at: str = "",
        occurred_start: str = "",
        occurred_end: str = "",
        extra_fm: dict[str, Any] | None = None,
        rejected_options: Sequence[str] | None = None,
        session_id: str = "",
    ) -> tuple[MemoryNote | None, dict[str, Any]]:
        clean_text = self._scrub((text or "").strip())
        if not clean_text:
            raise ValueError("Inbox memory text must not be empty")

        clean_why = self._scrub((why or "").strip())
        clean_triggers = _clean_str_list([self._scrub(str(x)) for x in (triggers or ())], limit=20)
        clean_entities = _clean_str_list([self._scrub(str(x)) for x in (entities or ())], limit=16)
        clean_tags = _clean_str_list([self._scrub(str(x)) for x in (tags or ())], limit=16, tag_mode=True)
        clean_rejected = _clean_str_list([self._scrub(str(x)) for x in (rejected_options or ())], limit=10)
        norm_srcs: list[str] = []
        for s in (related_sources or ()):
            s_str = self._scrub(str(s).strip())
            if s_str:
                norm_srcs.append(self.cfg.normalize_memory_ref(s_str) if self.cfg is not None else s_str)

        exp_str = (expires_at or "").strip()
        if exp_str:
            parsed_exp = parse_iso_shanghai(exp_str)
            if parsed_exp is None:
                raise ValueError(f"Invalid ISO-8601 expires_at timestamp: '{expires_at}'")
            exp_str = iso_shanghai(parsed_exp)
        in_occ_s = coerce_occurred_iso(occurred_start, role="start", strict=True) if (occurred_start or "").strip() else ""
        in_occ_e = coerce_occurred_iso(occurred_end, role="end", strict=True) if (occurred_end or "").strip() else ""
        if in_occ_s and in_occ_e:
            if parse_temporal_bound(in_occ_e, role="end") < parse_temporal_bound(in_occ_s, role="start"):
                raise ValueError(f"occurred_end ('{occurred_end}') must be >= occurred_start ('{occurred_start}')")

        default_kind = "insight" if self.flat_layout else "fact"
        k_norm = (kind or default_kind).strip().lower()
        if k_norm not in VALID_MEMORY_KINDS:
            k_norm = default_kind

        if self.flat_layout:
            sc_norm = "vault"
            proj_norm = ""
            agent_norm = ""
        else:
            sc_norm = (scope or ("project" if project else "global")).strip().lower()
            if sc_norm not in VALID_MEMORY_SCOPES or sc_norm == "vault":
                sc_norm = "project" if project else "global"
            proj_norm = self._scrub(project.strip()) if sc_norm == "project" else ""
            if sc_norm == "project" and not proj_norm:
                sc_norm = "global"
            agent_norm = self._scrub((agent or author or "").strip()) if sc_norm == "agent" else ""

        eff_imp = _clamp_importance(importance, default=DEFAULT_IMPORTANCE_BY_KIND.get(k_norm, 0.7))
        eff_extra = {
            str(k).strip().lower(): v
            for k, v in (extra_fm or {}).items()
            if str(k).strip().lower() not in _STANDARD_FRONTMATTER_KEYS
        }
        if project_path and project_path.strip():
            eff_extra["project_path"] = project_path.strip()
        now_utc = _utc_now()
        now_iso = _iso_utc(now_utc)
        author_clean = self._scrub((author or "harvester").strip())[:64] or "harvester"
        fp = self.normalize_fingerprint(clean_text)

        self._inbox_dir.mkdir(parents=True, exist_ok=True)
        with file_lock(self._lock_path, blocking=True):
            with self._lock:
                if self.is_recently_rejected(clean_text, ttl_days=30, now=now_utc):
                    return None, {"action": "skipped_rejected", "fingerprint": fp}

                for existing in self._list_inbox_unlocked():
                    if self.normalize_fingerprint(existing.text) == fp:
                        return existing, {"action": "inbox_duplicate", "fingerprint": fp}

                ts_slug = slug_shanghai(now_utc)
                digest = hashlib.sha256(f"{ts_slug}:{fp}".encode("utf-8")).hexdigest()[:6]
                cand_id = f"inbox-{ts_slug}-{digest}"
                out_path = self._inbox_dir / f"{cand_id}.md"
                while out_path.exists():
                    digest = hashlib.sha256(f"{cand_id}:{os.urandom(4).hex()}".encode("utf-8")).hexdigest()[:6]
                    cand_id = f"inbox-{ts_slug}-{digest}"
                    out_path = self._inbox_dir / f"{cand_id}.md"

                inbox_refs = (
                    (_build_proof_ref(author_clean, session_id=session_id),)
                    if _env_flag_enabled("WCTX_MEMORY_PROOF_COUNT", True)
                    else ()
                )
                note = MemoryNote(
                    note_id=cand_id,
                    kind=k_norm,
                    status="archived",
                    author=author_clean,
                    created_at=now_iso,
                    related_sources=tuple(norm_srcs),
                    tags=tuple(clean_tags),
                    text=clean_text,
                    file_path=out_path,
                    tokens=self._note_token_set(
                        text=clean_text,
                        why=clean_why,
                        triggers=tuple(clean_triggers),
                        entities=tuple(clean_entities),
                        tags=tuple(clean_tags),
                        related_sources=tuple(norm_srcs),
                        rejected_options=tuple(clean_rejected),
                    ),
                    scope=sc_norm,
                    project=proj_norm,
                    agent=agent_norm,
                    pinned=False,
                    importance=eff_imp,
                    updated_at=now_iso,
                    valid_from=now_iso,
                    valid_until="",
                    expires_at=exp_str,
                    supersedes="",
                    superseded_by="",
                    consolidated_into="",
                    why=clean_why,
                    triggers=tuple(clean_triggers),
                    entities=tuple(clean_entities),
                    trust_tier=TRUST_TIER_UNTRUSTED,
                    rejected_options=tuple(clean_rejected),
                    extra_fm=eff_extra,
                    proof_count=1,
                    proof_refs=inbox_refs,
                    evolution=(),
                    occurred_start=in_occ_s,
                    occurred_end=in_occ_e,
                )
                self._write_note_file(note)
                return note, {"action": "queued_inbox", "fingerprint": fp}

    def approve_inbox(
        self,
        note_id: str,
        *,
        supersedes: str = "",
        auto_merge: bool = True,
        auto_supersede: bool = True,
    ) -> tuple[MemoryNote, dict[str, Any]]:
        nid = (note_id or "").strip()
        if not nid:
            raise ValueError("note_id must not be empty")
        now_utc = _utc_now()
        now_iso = _iso_utc(now_utc)
        self.root_dir.mkdir(parents=True, exist_ok=True)
        with file_lock(self._lock_path, blocking=True):
            with self._lock:
                items = {n.note_id: n for n in self._list_inbox_unlocked()}
                src_note = items.get(nid)
                if src_note is None or not src_note.file_path.is_file():
                    raise ValueError(f"Inbox item not found: {nid}")

                con, notes_map = self._sync_locked()
                with closing(con):
                    eff_supersedes = (supersedes or "").strip()
                    old_target: MemoryNote | None = None
                    similar_existing: list[dict[str, Any]] = []
                    auto_sup_meta: dict[str, str] = {}
                    blocked_reasons: dict[str, str] = {}

                    if eff_supersedes:
                        old_target = notes_map.get(eff_supersedes)
                        if old_target is None or not old_target.file_path.is_file():
                            raise ValueError(f"Superseded memory note not found: {eff_supersedes}")
                        if old_target.status != "active":
                            raise ValueError(f"Cannot supersede non-active memory note: {eff_supersedes}")
                    else:
                        merge_target, similar_existing = self._find_dedup_and_conflicts(
                            con=con,
                            notes_map=notes_map,
                            text=src_note.text,
                            tokens=src_note.tokens,
                            kind=src_note.kind,
                            scope=src_note.scope,
                            project=src_note.project,
                            agent=src_note.agent,
                            entities=src_note.entities,
                            related_sources=src_note.related_sources,
                        )
                        if merge_target is not None and auto_merge:
                            merged_triggers = tuple(_clean_str_list([*merge_target.triggers, *src_note.triggers], limit=20))
                            merged_entities = tuple(_clean_str_list([*merge_target.entities, *src_note.entities], limit=16))
                            merged_tags = tuple(_clean_str_list([*merge_target.tags, *src_note.tags], limit=16, tag_mode=True))
                            merged_rejected = tuple(_clean_str_list([*merge_target.rejected_options, *src_note.rejected_options], limit=10))
                            merged_text = src_note.text if len(src_note.text) > len(merge_target.text) else merge_target.text
                            merged_why = src_note.why or merge_target.why
                            m_pinned = merge_target.pinned or ((not self.flat_layout) and (src_note.kind in CORE_MEMORY_KINDS))
                            m_extra = {**(merge_target.extra_fm or {}), **(src_note.extra_fm or {})}
                            src_ref = (
                                src_note.proof_refs[0]
                                if src_note.proof_refs
                                else _build_proof_ref(src_note.author, day=(src_note.created_at or now_iso)[:10])
                            )
                            m_refs, m_cnt = _merge_proof(
                                merge_target.proof_refs,
                                merge_target.proof_count,
                                src_ref,
                                legacy_seed_ref=_build_proof_ref(
                                    merge_target.author,
                                    day=(merge_target.created_at or now_iso)[:10],
                                ),
                            )
                            m_evo = (
                                _append_evolution(
                                    merge_target.evolution,
                                    old_id=merge_target.note_id,
                                    old_text=merge_target.text,
                                    date_iso=now_iso,
                                    scrub_fn=self._scrub,
                                )
                                if merged_text != merge_target.text
                                else merge_target.evolution
                            )
                            m_occ_s, m_occ_e = (
                                merge_occurred_spans([merge_target, src_note])
                                if (note_has_explicit_occurred(src_note) or note_has_explicit_occurred(merge_target))
                                else ("", "")
                            )
                            merged_note = MemoryNote(
                                note_id=merge_target.note_id,
                                kind=merge_target.kind,
                                status="active",
                                author=merge_target.author,
                                created_at=merge_target.created_at,
                                related_sources=merge_target.related_sources,
                                tags=merged_tags,
                                text=merged_text,
                                file_path=merge_target.file_path,
                                tokens=self._note_token_set(
                                    text=merged_text,
                                    why=merged_why,
                                    triggers=merged_triggers,
                                    entities=merged_entities,
                                    tags=merged_tags,
                                    related_sources=merge_target.related_sources,
                                    rejected_options=merged_rejected,
                                ),
                                scope=merge_target.scope,
                                project=merge_target.project,
                                agent=merge_target.agent,
                                pinned=m_pinned,
                                importance=max(merge_target.importance, src_note.importance),
                                updated_at=now_iso,
                                valid_from=merge_target.valid_from or merge_target.created_at,
                                valid_until="",
                                expires_at=src_note.expires_at or merge_target.expires_at,
                                supersedes=merge_target.supersedes,
                                superseded_by=merge_target.superseded_by,
                                consolidated_into=merge_target.consolidated_into,
                                why=merged_why,
                                triggers=merged_triggers,
                                entities=merged_entities,
                                access_count=merge_target.access_count,
                                last_accessed_at=merge_target.last_accessed_at,
                                trust_tier=TRUST_TIER_CONFIRMED,
                                rejected_options=merged_rejected,
                                extra_fm=m_extra,
                                proof_count=m_cnt,
                                proof_refs=m_refs,
                                evolution=m_evo,
                                occurred_start=m_occ_s,
                                occurred_end=m_occ_e,
                            )
                            mtime_ns = self._write_note_file(merged_note)
                            self._begin_immediate(con)
                            try:
                                self._upsert_sql_row(con, merged_note, mtime_ns)
                                self._commit(con)
                            except Exception:
                                self._rollback(con)
                                raise
                            try:
                                src_note.file_path.unlink()
                            except OSError:
                                pass
                            notes_map[merged_note.note_id] = merged_note
                            self._notes_by_id = notes_map
                            self._cached_sig = self._compute_disk_signature()[0]
                            if not self.flat_layout:
                                if merged_note.scope == "project" and merged_note.project:
                                    self._touch_project_unlocked(
                                        merged_note.project,
                                        project_path=str((merged_note.extra_fm or {}).get("project_path") or ""),
                                        now_iso=now_iso,
                                        reactivate=True,
                                        reactivate_archived=False,
                                    )
                                self._write_core_file_locked(list(notes_map.values()))
                            rem_sim = [s for s in similar_existing if s.get("id") != merged_note.note_id]
                            app_meta: dict[str, Any] = {
                                "action": "approved_merged",
                                "from_inbox_id": nid,
                                "merged_into": merged_note.note_id,
                            }
                            if rem_sim:
                                app_meta["similar_existing"] = rem_sim
                            return merged_note, app_meta

                        if merge_target is not None:
                            if all(s.get("id") != merge_target.note_id for s in similar_existing):
                                similar_existing = [self._merge_skipped_conflict_entry(merge_target), *similar_existing][:4]

                        if auto_supersede and similar_existing:
                            sel_old, sel_info, blocked_reasons = self._select_auto_supersede_candidate(
                                similar_existing=similar_existing,
                                notes_map=notes_map,
                                eff_tier=TRUST_TIER_CONFIRMED,
                                author_clean=src_note.author,
                                from_inbox=True,
                            )
                            if sel_old is not None:
                                old_target = sel_old
                                eff_supersedes = sel_old.note_id
                                auto_sup_meta = {
                                    "auto_superseded_id": sel_old.note_id,
                                    "auto_supersede_reason": str((sel_info or {}).get("reason") or ""),
                                }

                    ts_slug = slug_shanghai(now_utc)
                    digest = hashlib.sha256(f"{ts_slug}:{src_note.note_id}:{src_note.text}".encode("utf-8")).hexdigest()[:6]
                    new_id = f"mem-{ts_slug}-{digest}"
                    target_dir = self._target_dir_for(src_note.scope, src_note.project, src_note.agent)
                    out_path = target_dir / f"{new_id}.md"
                    while out_path.exists():
                        digest = hashlib.sha256(f"{new_id}:{os.urandom(4).hex()}".encode("utf-8")).hexdigest()[:6]
                        new_id = f"mem-{ts_slug}-{digest}"
                        out_path = target_dir / f"{new_id}.md"

                    eff_pinned = (not self.flat_layout) and (src_note.kind in CORE_MEMORY_KINDS)
                    app_evo = (
                        _append_evolution(
                            old_target.evolution,
                            old_id=old_target.note_id,
                            old_text=old_target.text,
                            date_iso=now_iso,
                            scrub_fn=self._scrub,
                        )
                        if old_target is not None
                        else src_note.evolution
                    )
                    approved_note = MemoryNote(
                        note_id=new_id,
                        kind=src_note.kind,
                        status="active",
                        author=src_note.author,
                        created_at=src_note.created_at or now_iso,
                        related_sources=src_note.related_sources,
                        tags=src_note.tags,
                        text=src_note.text,
                        file_path=out_path,
                        tokens=src_note.tokens,
                        scope=src_note.scope,
                        project=src_note.project,
                        agent=src_note.agent,
                        pinned=eff_pinned,
                        importance=src_note.importance,
                        updated_at=now_iso,
                        valid_from=src_note.valid_from or src_note.created_at or now_iso,
                        valid_until="",
                        expires_at=src_note.expires_at,
                        supersedes=eff_supersedes,
                        superseded_by="",
                        consolidated_into="",
                        why=src_note.why,
                        triggers=src_note.triggers,
                        entities=src_note.entities,
                        trust_tier=TRUST_TIER_CONFIRMED,
                        rejected_options=src_note.rejected_options,
                        extra_fm=dict(src_note.extra_fm or {}),
                        proof_count=src_note.proof_count,
                        proof_refs=src_note.proof_refs,
                        evolution=app_evo,
                        occurred_start=src_note.occurred_start,
                        occurred_end=src_note.occurred_end,
                    )
                    rb_guard = _FileRollbackGuard() if old_target is not None else None
                    if rb_guard is not None:
                        assert old_target is not None
                        rb_guard.track_created(out_path)
                        rb_guard.snapshot(old_target.file_path)
                        rb_guard.snapshot(self._conflicts_path)
                    mtime_ns = self._write_note_file(approved_note)
                    action = "approved"
                    self._begin_immediate(con)
                    try:
                        self._upsert_sql_row(con, approved_note, mtime_ns)
                        notes_map[approved_note.note_id] = approved_note
                        if old_target is not None:
                            sup_old = MemoryNote(
                                note_id=old_target.note_id,
                                kind=old_target.kind,
                                status="superseded",
                                author=old_target.author,
                                created_at=old_target.created_at,
                                related_sources=old_target.related_sources,
                                tags=old_target.tags,
                                text=old_target.text,
                                file_path=old_target.file_path,
                                tokens=old_target.tokens,
                                scope=old_target.scope,
                                project=old_target.project,
                                agent=old_target.agent,
                                pinned=False,
                                importance=old_target.importance,
                                updated_at=now_iso,
                                valid_from=old_target.valid_from or old_target.created_at,
                                valid_until=now_iso,
                                expires_at=old_target.expires_at,
                                supersedes=old_target.supersedes,
                                superseded_by=approved_note.note_id,
                                consolidated_into=old_target.consolidated_into,
                                why=old_target.why,
                                triggers=old_target.triggers,
                                entities=old_target.entities,
                                access_count=old_target.access_count,
                                last_accessed_at=old_target.last_accessed_at,
                                trust_tier=old_target.trust_tier,
                                rejected_options=old_target.rejected_options,
                                extra_fm=old_target.extra_fm,
                                proof_count=old_target.proof_count,
                                proof_refs=old_target.proof_refs,
                                evolution=old_target.evolution,
                                occurred_start=old_target.occurred_start,
                                occurred_end=old_target.occurred_end,
                            )
                            old_m = self._write_note_file(sup_old)
                            self._upsert_sql_row(con, sup_old, old_m)
                            notes_map[sup_old.note_id] = sup_old
                            action = "approved_superseded"
                        self._commit(con)
                        if rb_guard is not None:
                            rb_guard.commit()
                    except Exception:
                        self._rollback(con)
                        if rb_guard is not None:
                            rb_guard.rollback()
                        raise

                    try:
                        src_note.file_path.unlink()
                    except OSError:
                        pass

                    self._notes_by_id = notes_map
                    self._cached_sig = self._compute_disk_signature()[0]
                    conflict_ids: list[str] = []
                    if old_target is None and similar_existing:
                        conflict_ids = self._record_conflicts_unlocked(
                            new_note=approved_note,
                            similar_existing=similar_existing,
                            now_utc=now_utc,
                            blocked_reasons=blocked_reasons,
                        )
                    if not self.flat_layout:
                        if approved_note.scope == "project" and approved_note.project:
                            self._touch_project_unlocked(
                                approved_note.project,
                                project_path=str((approved_note.extra_fm or {}).get("project_path") or ""),
                                now_iso=now_iso,
                                reactivate=True,
                                reactivate_archived=False,
                            )
                        self._write_core_file_locked(list(notes_map.values()))
                    res_meta: dict[str, Any] = {
                        "action": action,
                        "from_inbox_id": nid,
                    }
                    if auto_sup_meta:
                        res_meta.update(auto_sup_meta)
                    elif old_target is not None:
                        res_meta["superseded_id"] = old_target.note_id
                    if similar_existing and old_target is None:
                        res_meta["similar_existing"] = similar_existing
                    if conflict_ids:
                        res_meta["conflict_ids"] = conflict_ids
                    if blocked_reasons:
                        res_meta["blocked_reasons"] = blocked_reasons
                    return approved_note, res_meta

    def reject_inbox(self, note_id: str, *, reason: str = "", ttl_days: int = 30) -> dict[str, Any]:
        nid = (note_id or "").strip()
        if not nid:
            raise ValueError("note_id must not be empty")
        now_utc = _utc_now()
        now_iso = _iso_utc(now_utc)
        exp_iso = _iso_utc(now_utc + dt.timedelta(days=max(1, int(ttl_days))))
        with file_lock(self._lock_path, blocking=True):
            with self._lock:
                items = {n.note_id: n for n in self._list_inbox_unlocked()}
                target = items.get(nid)
                if target is None or not target.file_path.is_file():
                    raise ValueError(f"Inbox item not found: {nid}")
                fp = self.normalize_fingerprint(target.text)
                kept = [r for r in self._load_rejected_records_unlocked(now_utc) if r.get("fingerprint") != fp]
                kept.append({
                    "fingerprint": fp,
                    "inbox_id": nid,
                    "rejected_at": now_iso,
                    "expires_at": exp_iso,
                    "reason": self._scrub(reason.strip())[:200],
                })
                self._inbox_dir.mkdir(parents=True, exist_ok=True)
                atomic_write_text(
                    self._rejected_path,
                    "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept),
                )
                try:
                    target.file_path.unlink()
                except OSError:
                    pass
                return {"rejected": True, "id": nid, "fingerprint": fp, "expires_at": exp_iso}

    # -- FTS5 Recall & Multi-Signal Ranking -------------------------------- #

    @staticmethod
    def _fts_probe_ids(con: sqlite3.Connection, query: str, *, limit: int = 80) -> list[str]:
        q_toks, q_groups = tokenize_query(query)
        if not q_toks:
            return []

        def run_match(expr: str) -> list[tuple[str, float]]:
            if not expr.strip():
                return []
            try:
                return con.execute(
                    "SELECT id, bm25(fts_memories, 0.0, 2.2, 2.0, 1.8, 1.2) AS sc "
                    "FROM fts_memories WHERE fts_memories MATCH ? ORDER BY sc LIMIT ?",
                    (expr, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                return []

        scores: dict[str, float] = {}
        if q_groups:
            and_parts = [
                "(" + " OR ".join(encode_fts_token(t) for t in sorted(g)) + ")"
                for g in q_groups[:4]
                if g
            ]
            if and_parts:
                for nid, sc in run_match(" AND ".join(and_parts)):
                    scores[str(nid)] = min(scores.get(str(nid), 0.0), float(sc))

        if len(scores) < min(limit, 24):
            or_expr = " OR ".join(encode_fts_token(t) for t in list(dict.fromkeys(q_toks))[:24])
            for nid, sc in run_match(or_expr):
                scores[str(nid)] = min(scores.get(str(nid), 0.0), float(sc))

        return [k for k, _ in sorted(scores.items(), key=lambda kv: (kv[1], kv[0]))]

    def _fts_probe_scores(
        self,
        con: sqlite3.Connection,
        query: str,
        *,
        limit: int = 80,
        allowed_ids: Sequence[str] | set[str] | frozenset[str] | None = None,
    ) -> dict[str, float]:
        q_toks, q_groups = tokenize_query(query)
        if not q_toks:
            return {}
        if allowed_ids is not None:
            id_list = sorted({str(x) for x in allowed_ids if str(x)})
            if not id_list:
                return {}
            chunks = [id_list[i:i + 500] for i in range(0, len(id_list), 500)]
        else:
            chunks = None

        def run_match(expr: str) -> list[tuple[str, float]]:
            if not expr.strip():
                return []
            if chunks is None:
                try:
                    return con.execute(
                        "SELECT id, bm25(fts_memories, 0.0, 2.2, 2.0, 1.8, 1.2) AS sc "
                        "FROM fts_memories WHERE fts_memories MATCH ? ORDER BY sc LIMIT ?",
                        (expr, limit),
                    ).fetchall()
                except sqlite3.OperationalError:
                    return []
            collected: list[tuple[str, float]] = []
            for ch in chunks:
                ph = ",".join("?" for _ in ch)
                try:
                    rows = con.execute(
                        f"SELECT id, bm25(fts_memories, 0.0, 2.2, 2.0, 1.8, 1.2) AS sc "
                        f"FROM fts_memories WHERE fts_memories MATCH ? AND id IN ({ph}) "
                        f"ORDER BY sc LIMIT ?",
                        (expr, *ch, limit),
                    ).fetchall()
                    collected.extend(rows)
                except sqlite3.OperationalError:
                    continue
            return collected

        scores: dict[str, float] = {}
        if q_groups:
            and_parts = [
                "(" + " OR ".join(encode_fts_token(t) for t in sorted(g)) + ")"
                for g in q_groups[:4]
                if g
            ]
            if and_parts:
                for nid, sc in run_match(" AND ".join(and_parts)):
                    scores[str(nid)] = max(scores.get(str(nid), 0.0), max(0.1, -float(sc)))

        if len(scores) < min(limit, 24):
            or_expr = " OR ".join(encode_fts_token(t) for t in list(dict.fromkeys(q_toks))[:24])
            for nid, sc in run_match(or_expr):
                # Slightly discount pure-OR rescue vs AND hits
                scores[str(nid)] = max(scores.get(str(nid), 0.0), max(0.08, -float(sc) * 0.85))
        if len(scores) > limit:
            top_items = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
            return dict(top_items)
        return scores

    def _matches_scope_filter(
        self,
        note: MemoryNote,
        *,
        scope: str,
        project: str,
        agent: str,
    ) -> bool:
        if scope == "all":
            return True
        if scope == "global":
            return note.scope == "global"
        if scope == "project":
            return note.scope == "project" and (not project or note.project == project)
        if scope == "agent":
            return note.scope == "agent" and (not agent or note.agent == agent)
        if scope == "vault":
            return note.scope == "vault"
        # scope == "auto"
        if note.scope == "global":
            return True
        if note.scope == "vault":
            return True
        if note.scope == "project":
            return bool(project and note.project == project)
        if note.scope == "agent":
            return bool(agent and note.agent == agent)
        return False

    def recall(
        self,
        query: str = "",
        *,
        scope: str = "auto",
        project: str = "",
        agent: str = "",
        kind: str | None = None,
        tags: Sequence[str] | None = None,
        include_history: bool = False,
        include_dormant: bool = False,
        min_score: float | None = None,
        as_of: str = "",
        time_from: str = "",
        time_to: str = "",
        temporal_boost: bool = True,
        dormant_days: int = DEFAULT_PROJECT_DORMANT_DAYS,
        limit: int = 12,
        record_access: bool = False,
    ) -> list[tuple[MemoryNote, float]]:
        """Retrieve or list memories with Core-first ordering, project lifecycle filtering, bi-temporal windows, and FTS5 ranking."""
        temporal_on = _env_flag_enabled("WCTX_MEMORY_TEMPORAL", True)
        as_of_s = (as_of or "").strip()
        tf_s = (time_from or "").strip()
        tt_s = (time_to or "").strip()
        explicit_window = bool(as_of_s or tf_s or tt_s)
        if explicit_window and not temporal_on:
            raise ValueError("Temporal queries are disabled via WCTX_MEMORY_TEMPORAL=0")

        eval_now = _utc_now()
        if as_of_s:
            eval_now = parse_temporal_bound(as_of_s, role="point")
        win_start_dt = parse_temporal_bound(tf_s, role="start") if tf_s else None
        win_end_dt = parse_temporal_bound(tt_s, role="end") if tt_s else None
        if win_start_dt is not None and win_end_dt is not None and win_start_dt > win_end_dt:
            raise ValueError(f"time_from ('{tf_s}') must be <= time_to ('{tt_s}')")

        notes_map = self._ensure_synced()
        if not notes_map:
            return []

        now = eval_now
        lim = max(1, min(int(limit or 12), 50))
        sc_filter = (scope or "auto").strip().lower()
        req_tags = {t.strip().lower() for t in (tags or ()) if str(t).strip()}
        req_kind = _canonical_kind(kind) if (kind and kind not in {"", "all"}) else ""
        q_clean = (query or "").strip()
        as_of_strict = _env_flag_enabled("WCTX_MEMORY_AS_OF_STRICT", False)

        proj_lifecycles = (
            self._collect_project_lifecycles(
                notes_map,
                now=now,
                dormant_days=dormant_days,
                as_of_active=bool(as_of_s),
            )
            if not self.flat_layout
            else {}
        )
        unlocked_dormant_ids: set[str] = set()
        mentioned_note_ids: set[str] = set()

        def eligible(n: MemoryNote) -> bool:
            if as_of_s:
                if _is_expired(n.expires_at, now):
                    return False
                vf_raw = (n.valid_from or n.created_at or "").strip()
                if vf_raw:
                    try:
                        if parse_temporal_bound(vf_raw, role="start") > now:
                            return False
                    except ValueError:
                        pass
                vu_raw = (n.valid_until or "").strip()
                if vu_raw:
                    try:
                        if is_date_only_str(vu_raw):
                            vu_dt = parse_temporal_bound(vu_raw, role="end")
                            if now > vu_dt:
                                return False
                        else:
                            vu_dt = parse_temporal_bound(vu_raw, role="point")
                            if now >= vu_dt:
                                return False
                    except ValueError:
                        pass
                elif n.status in {"superseded", "consolidated", "archived"} and not include_history:
                    return False
            elif not include_history:
                if n.status != "active" or _is_expired(n.expires_at, now):
                    return False

            if win_start_dt is not None or win_end_dt is not None:
                ev_sp = note_event_span(n)
                if ev_sp is None:
                    if as_of_strict:
                        return False
                else:
                    try:
                        ev_s = parse_temporal_bound(ev_sp[0], role="start")
                        ev_e = parse_temporal_bound(ev_sp[1], role="end")
                        lo = win_start_dt if win_start_dt is not None else ev_s
                        hi = win_end_dt if win_end_dt is not None else ev_e
                        if not spans_overlap(ev_s, ev_e, lo, hi):
                            return False
                    except ValueError:
                        if as_of_strict:
                            return False

            if not self.flat_layout and n.scope == "project" and n.project:
                pm = proj_lifecycles.get(n.project)
                p_status = str(pm.get("status") or "active") if pm else "active"
                p_disp = str(pm.get("display_name") or project_display_name(n.project)) if pm else project_display_name(n.project)
                mentioned = bool(q_clean and _query_mentions_project(q_clean, n.project, p_disp))

                scope_ok = self._matches_scope_filter(n, scope=sc_filter, project=project, agent=agent)
                if not scope_ok and sc_filter == "auto" and mentioned and (include_history or p_status in {"active", "dormant"}):
                    scope_ok = True
                if not scope_ok:
                    return False

                if not include_history:
                    if p_status == "archived":
                        return False
                    if p_status == "dormant":
                        directly_asked = (
                            bool(include_dormant)
                            or (sc_filter == "project" and bool(project) and n.project == project)
                            or mentioned
                        )
                        if not directly_asked:
                            return False
                        unlocked_dormant_ids.add(n.note_id)
                if mentioned:
                    mentioned_note_ids.add(n.note_id)
            else:
                if not self._matches_scope_filter(n, scope=sc_filter, project=project, agent=agent):
                    return False

            if req_kind and _canonical_kind(n.kind) != req_kind:
                return False
            if req_tags:
                note_tags = {t.lower() for t in n.tags}
                if not req_tags.issubset(note_tags):
                    return False
            return True

        pool = [n for n in notes_map.values() if eligible(n)]
        if not pool:
            return []

        if not q_clean:
            def bootstrap_key(n: MemoryNote) -> tuple[Any, ...]:
                is_proj = 1 if (project and n.scope == "project" and n.project == project) else 0
                is_core = 1 if (n.trust_tier >= TRUST_TIER_CONFIRMED and (n.pinned or n.kind in CORE_MEMORY_KINDS)) else 0
                return (
                    is_core,
                    is_proj,
                    1 if n.scope == "global" else 0,
                    n.importance,
                    n.updated_at or n.created_at,
                )

            pool.sort(key=bootstrap_key, reverse=True)
            picked = [(n, round(n.importance + (1.0 if n.pinned else 0.0), 4)) for n in pool[:lim]]
            if record_access and picked:
                self._bump_access([n.note_id for n, _ in picked], _utc_now())
            return picked

        q_toks, q_groups = tokenize_query(q_clean)
        q_tok_set = set(q_toks)
        q_low = q_clean.lower()
        pool_by_id = {n.note_id: n for n in pool}

        temporal_boost_active = (
            bool(temporal_boost)
            and temporal_on
            and _env_flag_enabled("WCTX_MEMORY_TEMPORAL_BOOST", True)
            and (not explicit_window)
        )
        q_span = None
        nl_span_bounds: tuple[dt.datetime, dt.datetime] | None = None
        nl_temporal_match_ids: set[str] = set()
        fts_query = q_clean
        if temporal_boost_active:
            q_span = extract_query_temporal_span(q_clean, now=now)
            if q_span is not None:
                try:
                    nl_span_bounds = (
                        parse_temporal_bound(q_span.start_iso, role="start"),
                        parse_temporal_bound(q_span.end_iso, role="end"),
                    )
                    stripped_q = strip_query_temporal_span(q_clean, q_span)
                    if stripped_q and stripped_q != q_clean:
                        fts_query = stripped_q
                        q_toks, q_groups = tokenize_query(fts_query)
                        q_tok_set = set(q_toks)
                        q_low = fts_query.lower()
                except ValueError:
                    nl_span_bounds = None

        t_status_cache: dict[str, str] = {}

        def _temporal_status(n: MemoryNote) -> str:
            """Memoized 'match' | 'mismatch' | 'none' check against extracted NL span."""
            if not temporal_boost_active or nl_span_bounds is None:
                return "none"
            cached = t_status_cache.get(n.note_id)
            if cached is not None:
                return cached
            ev_sp = note_event_span(n)
            if ev_sp is None:
                t_status_cache[n.note_id] = "none"
                return "none"
            try:
                ev_s = parse_temporal_bound(ev_sp[0], role="start")
                ev_e = parse_temporal_bound(ev_sp[1], role="end")
            except ValueError:
                t_status_cache[n.note_id] = "none"
                return "none"
            if spans_overlap(ev_s, ev_e, nl_span_bounds[0], nl_span_bounds[1]):
                nl_temporal_match_ids.add(n.note_id)
                t_status_cache[n.note_id] = "match"
                return "match"
            t_status_cache[n.note_id] = "mismatch"
            return "mismatch"

        def _temporal_mult(n: MemoryNote) -> float:
            st = _temporal_status(n)
            if st == "match":
                return 1.35
            if st == "mismatch":
                return 0.85
            return 1.0

        if not self._db_path.is_file():
            return []
        try:
            with self._open_ro() as con:
                fts_allowed = list(pool_by_id.keys()) if (explicit_window and len(pool_by_id) < len(notes_map)) else None
                fts_scores = self._fts_probe_scores(con, fts_query, limit=80, allowed_ids=fts_allowed)
                if not fts_scores and fts_query != q_clean:
                    fts_query = q_clean
                    q_toks, q_groups = tokenize_query(q_clean)
                    q_tok_set = set(q_toks)
                    q_low = q_clean.lower()
                    fts_scores = self._fts_probe_scores(con, q_clean, limit=80, allowed_ids=fts_allowed)
        except sqlite3.Error:
            return []

        def _score_factors(n: MemoryNote) -> tuple[float, float, float, float, float]:
            imp_factor = (0.7 + 0.6 * n.importance) * (1.15 if n.pinned else 1.0)
            if (project and n.scope == "project" and n.project == project) or (n.note_id in mentioned_note_ids):
                scope_aff = 1.25 if (project and n.scope == "project" and n.project == project) else 1.15
            elif n.scope == "vault":
                scope_aff = 1.20
            elif n.scope == "global":
                scope_aff = 1.0
            elif agent and n.scope == "agent" and n.agent == agent:
                scope_aff = 1.05
            else:
                scope_aff = 0.65
            if temporal_on and n.kind in {"episode", "decision"} and (n.occurred_end or n.occurred_start):
                anchor_ts = n.occurred_end or n.occurred_start
            else:
                anchor_ts = _latest_activity_iso(n.last_accessed_at, n.updated_at, n.created_at)
            if temporal_boost_active and nl_span_bounds is not None and _temporal_status(n) == "match":
                # Anchor decay to span end (never after now) with floor=0.85 to keep intra-window recency
                # while eliminating cross-year age penalty on explicitly requested historical periods
                decay = _recency_decay(
                    n.kind,
                    anchor_ts,
                    min(now, nl_span_bounds[1]),
                    pinned=n.pinned,
                    floor=0.85,
                )
            else:
                decay = _recency_decay(n.kind, anchor_ts, now, pinned=n.pinned)
            reinf = 1.0 + 0.05 * min(n.access_count, 6)
            p_status = (proj_lifecycles.get(n.project) or {}).get("status", "active") if (not self.flat_layout and n.scope == "project" and n.project) else "active"
            dormant_mult = 0.75 if p_status == "dormant" else 1.0
            return imp_factor, scope_aff, decay, reinf, dormant_mult

        def _floor_for(n: MemoryNote) -> float:
            if min_score is not None:
                return max(0.0, float(min_score))
            if include_history or explicit_window:
                return 0.0
            if (n.note_id in unlocked_dormant_ids) or (temporal_boost_active and n.note_id in nl_temporal_match_ids):
                return 0.012
            return DEFAULT_RECALL_MIN_SCORE

        # Step 1: Build real_raw from chunked FTS5
        real_raw: list[tuple[MemoryNote, float]] = []
        for nid, bm25_pos in fts_scores.items():
            n = pool_by_id.get(nid)
            if n is None:
                continue
            trig_toks = set(tokenize(" ".join(n.triggers)))
            ent_toks = set(tokenize(" ".join(n.entities)))
            hit_groups = sum(1 for g in q_groups if g & n.tokens) if q_groups else 0
            cov_mult = 1.0 + (1.2 * (hit_groups / len(q_groups)) if q_groups else 0.0)
            trigger_bonus = 1.25 if (q_tok_set & trig_toks) else (1.15 if (q_tok_set & ent_toks) else 1.0)
            imp_factor, scope_aff, decay, reinf, dormant_mult = _score_factors(n)
            t_mult = _temporal_mult(n)
            final_sc = bm25_pos * cov_mult * trigger_bonus * imp_factor * scope_aff * decay * reinf * dormant_mult * t_mult
            real_raw.append((n, final_sc))

        # Step 2: Filter real_kept by floor BEFORE checking fallback
        real_raw_ids = {n.note_id for n, _ in real_raw}
        real_kept = [(n, sc) for n, sc in real_raw if sc >= _floor_for(n)]

        # Step 3: Exact substring fallback over pool \ real_raw
        fb_kept: list[tuple[MemoryNote, float]] = []
        seen_fb: set[str] = set()
        if explicit_window or len(real_kept) < lim:
            for n in pool:
                if n.note_id in real_raw_ids or n.note_id in seen_fb:
                    continue
                hay = f"{n.text} {' '.join(n.triggers)} {' '.join(n.entities)} {' '.join(n.tags)} {n.why}".lower()
                if q_low in hay:
                    imp_factor, scope_aff, decay, _reinf, dormant_mult = _score_factors(n)
                    t_mult = _temporal_mult(n)
                    raw_fb_sc = 0.5 * imp_factor * scope_aff * decay * dormant_mult * t_mult
                    if raw_fb_sc >= _floor_for(n):
                        fb_kept.append((n, raw_fb_sc))
                        seen_fb.add(n.note_id)

        # Step 4: Project-mention rescue (hit_projects computed from real_kept + fb_kept)
        if mentioned_note_ids:
            hit_projects = {n.project for n, _ in (*real_kept, *fb_kept) if n.scope == "project" and n.project}
            seen_hits = real_raw_ids | seen_fb
            for n in pool:
                if n.note_id in mentioned_note_ids and n.project not in hit_projects and n.note_id not in seen_hits:
                    imp_factor, scope_aff, decay, _reinf, dormant_mult = _score_factors(n)
                    t_mult = _temporal_mult(n)
                    raw_resc_sc = 0.35 * imp_factor * scope_aff * decay * dormant_mult * t_mult
                    if raw_resc_sc >= _floor_for(n):
                        fb_kept.append((n, raw_resc_sc))
                        seen_fb.add(n.note_id)
                        seen_hits.add(n.note_id)

        # Step 5: Tier-aware fallback cap (monotone across mixed floors)
        capped_fb: list[tuple[MemoryNote, float]] = []
        for n, raw_sc in fb_kept:
            nf = _floor_for(n)
            min_real_tier = min((sc for rn, sc in real_kept if _floor_for(rn) >= nf), default=None)
            if min_real_tier is not None:
                sc = min(raw_sc, min(min_real_tier, max(nf, min_real_tier * 0.85)))
            else:
                sc = raw_sc
            capped_fb.append((n, sc))

        # Step 6: Global monotone sort (score desc, real BM25 before fallback, timestamp desc, id desc)
        combined: list[tuple[MemoryNote, float, int]] = (
            [(n, sc, 1) for n, sc in real_kept]
            + [(n, sc, 0) for n, sc in capped_fb]
        )
        combined.sort(
            key=lambda x: (x[1], x[2], x[0].updated_at or x[0].created_at, x[0].note_id),
            reverse=True,
        )
        picked = [(n, sc) for n, sc, _is_real in combined[:lim]]
        if record_access and picked:
            self._bump_access([n.note_id for n, _ in picked], _utc_now())
        return picked

    def _bump_access(self, note_ids: Sequence[str], now: dt.datetime) -> None:
        if not note_ids or not self._db_path.is_file():
            return
        now_iso = _iso_utc(now)
        try:
            with file_lock(self._lock_path, blocking=True):
                with self._lock:
                    touched_projects: set[str] = set()
                    with closing(self._connect()) as con:
                        try:
                            self._begin_immediate(con)
                            for nid in note_ids:
                                con.execute(
                                    "UPDATE memories SET access_count = access_count + 1, last_accessed_at = ? WHERE id = ?",
                                    (now_iso, nid),
                                )
                                note_obj = self._notes_by_id.get(nid)
                                if note_obj is not None:
                                    note_obj.access_count += 1
                                    note_obj.last_accessed_at = now_iso
                                    if not self.flat_layout and note_obj.scope == "project" and note_obj.project:
                                        touched_projects.add(note_obj.project)
                            self._commit(con)
                        except Exception:
                            self._rollback(con)
                            raise
                    for pk in touched_projects:
                        meta = self._read_project_meta_raw(pk)
                        if str(meta.get("status") or "active").strip().lower() == "active":
                            self._touch_project_unlocked(
                                pk,
                                now_iso=now_iso,
                                reactivate=False,
                                reactivate_archived=False,
                            )
        except (sqlite3.Error, OSError):
            pass

    # -- Mechanical Lint (zero-LLM) ---------------------------------------- #

    def lint_memory(
        self,
        *,
        apply_expire: bool = True,
        dormant_days: int = DEFAULT_PROJECT_DORMANT_DAYS,
        apply_project_lifecycle: bool = True,
    ) -> dict[str, Any]:
        """Zero-LLM audit & cleanup: expire TTL notes, evaluate project dormancy, detect duplicates."""
        now = _utc_now()
        now_iso = _iso_utc(now)
        expired_ids: list[str] = []

        if apply_expire and self.root_dir.exists():
            all_active = self.list_notes(status="active", include_expired=True)
            for n in all_active:
                if _is_expired(n.expires_at, now):
                    if self.update_status(n.note_id, "archived", reason="ttl-expired"):
                        expired_ids.append(n.note_id)

        notes_count = self.rebuild_index() if self.root_dir.exists() else 0
        active_notes = self.list_notes(status="active")

        projects_summary: dict[str, Any] = {
            "dormant_days": max(1, int(dormant_days or DEFAULT_PROJECT_DORMANT_DAYS)),
            "active_count": 0,
            "dormant_count": 0,
            "archived_count": 0,
            "newly_dormant": [],
            "dormant_projects": [],
            "archived_projects": [],
        }
        if not self.flat_layout and self.root_dir.exists():
            proj_rows = self.list_projects(dormant_days=dormant_days)
            to_persist = [
                p for p in proj_rows
                if p.get("stored_status") == "active" and p.get("status") == "dormant"
            ]
            if apply_project_lifecycle and to_persist:
                with file_lock(self._lock_path, blocking=True):
                    with self._lock:
                        for p in to_persist:
                            pk = str(p["project"])
                            raw = dict(self._read_project_meta_raw(pk))
                            raw["project"] = pk
                            raw["display_name"] = project_display_name(pk)
                            raw["status"] = "dormant"
                            raw["status_reason"] = str(p.get("reason") or "auto_dormant")
                            raw["status_updated_at"] = now_iso
                            if p.get("last_active_at"):
                                raw["last_active_at"] = p["last_active_at"]
                            raw["updated_at"] = now_iso
                            self._write_project_meta_unlocked(pk, raw)
                        self._write_core_file_locked(list(self._notes_by_id.values()))
                proj_rows = self.list_projects(dormant_days=dormant_days)

            projects_summary["active_count"] = sum(1 for p in proj_rows if p["status"] == "active")
            projects_summary["dormant_count"] = sum(1 for p in proj_rows if p["status"] == "dormant")
            projects_summary["archived_count"] = sum(1 for p in proj_rows if p["status"] == "archived")
            projects_summary["newly_dormant"] = [p["project"] for p in to_persist]
            projects_summary["dormant_projects"] = [
                {"project": p["project"], "reason": p["reason"], "last_active_at": p["last_active_at"], "active_notes": p["active_notes"]}
                for p in proj_rows
                if p["status"] == "dormant"
            ]
            projects_summary["archived_projects"] = [
                {"project": p["project"], "reason": p["reason"], "active_notes": p["active_notes"]}
                for p in proj_rows
                if p["status"] == "archived"
            ]

        thin_triggers = [
            {"id": n.note_id, "kind": n.kind, "scope": n.scope, "text": n.text[:140]}
            for n in active_notes
            if not n.triggers and n.kind != "errata"
        ]

        # Detect duplicate candidate clusters within same (scope, project)
        dup_clusters: list[dict[str, Any]] = []
        by_bucket: dict[tuple[str, str], list[MemoryNote]] = {}
        for n in active_notes:
            by_bucket.setdefault((n.scope, n.project), []).append(n)
        for (sc, proj), grp in by_bucket.items():
            visited: set[str] = set()
            for i, a in enumerate(grp):
                if a.note_id in visited:
                    continue
                cluster = [a]
                for b in grp[i + 1:]:
                    if b.note_id in visited:
                        continue
                    union = len(a.tokens | b.tokens)
                    jac = (len(a.tokens & b.tokens) / union) if union > 0 else 0.0
                    if jac >= 0.55:
                        cluster.append(b)
                        visited.add(b.note_id)
                if len(cluster) >= 2:
                    visited.add(a.note_id)
                    dup_clusters.append({
                        "scope": sc,
                        "project": proj,
                        "ids": [x.note_id for x in cluster],
                        "preview": [x.text[:100] for x in cluster],
                    })

        dangling_sources: list[dict[str, Any]] = []
        if self.cfg is not None:
            for n in active_notes:
                missing_s: list[str] = []
                for ref in n.related_sources:
                    if self.cfg.is_wiki_ref(ref):
                        if not (self.cfg.wiki_root / ref[len(self.cfg.wiki_prefix):]).is_file():
                            missing_s.append(ref)
                    else:
                        res = self.cfg.resolve_source_file(ref)
                        if res is None or not res[0].exists():
                            missing_s.append(ref)
                if missing_s:
                    dangling_sources.append({"id": n.note_id, "missing_sources": missing_s})

        stale_episodes = [
            {"id": n.note_id, "created_at": n.created_at, "text": n.text[:120]}
            for n in active_notes
            if _canonical_kind(n.kind) == "episode"
            and (_parse_iso_utc(n.updated_at or n.created_at) or now) < (now - dt.timedelta(days=45))
        ]

        inverted_occurred: list[str] = []
        for n in self.list_notes(status=None, include_expired=True):
            if not n.file_path.is_file():
                continue
            try:
                fm_raw, _ = split_frontmatter(n.file_path.read_text(encoding="utf-8", errors="replace"))
                fm_meta = _parse_simple_note_frontmatter(fm_raw) if fm_raw else {}
                raw_os = coerce_occurred_iso(fm_meta.get("occurred_start"), role="start", strict=False)
                raw_oe = coerce_occurred_iso(fm_meta.get("occurred_end"), role="end", strict=False)
                if raw_os and raw_oe and parse_temporal_bound(raw_oe, role="end") < parse_temporal_bound(raw_os, role="start"):
                    inverted_occurred.append(n.note_id)
            except (OSError, ValueError):
                continue

        return {
            "total_indexed": notes_count,
            "active_count": len(active_notes),
            "expired_archived": expired_ids,
            "thin_triggers_count": len(thin_triggers),
            "thin_triggers": thin_triggers[:30],
            "duplicate_clusters": dup_clusters,
            "id_collisions": list(self._id_collisions),
            "inverted_occurred": inverted_occurred,
            "dangling_sources": dangling_sources,
            "stale_episodes": stale_episodes[:30],
            "open_conflicts_count": len(self.list_conflicts(status="open")),
            "projects": projects_summary,
            "core_path": str(self._core_path) if not self.flat_layout else "",
        }

    # -- JSON import (magpie-memory compatible) ---------------------------- #

    def import_json_items(self, items: Sequence[dict], *, default_author: str = "imported") -> list[str]:
        created: list[str] = []
        for row in items:
            if not isinstance(row, dict):
                continue
            txt = str(row.get("text") or row.get("content") or "").strip()
            if not txt:
                continue
            raw_kind = str(row.get("kind") or ("insight" if self.flat_layout else "fact")).strip().lower()
            mapped_kind = raw_kind if raw_kind in VALID_MEMORY_KINDS else ("insight" if self.flat_layout else "fact")

            raw_scope = str(row.get("scope") or "").strip().lower()
            proj_raw = str(row.get("project") or "").strip()
            proj_key = ""
            if not self.flat_layout and proj_raw:
                proj_key, _, _ = resolve_project_key(proj_raw)
                if not proj_key:
                    proj_key = proj_raw
            if self.flat_layout:
                eff_scope = "vault"
            elif raw_scope in {"global", "project", "agent"}:
                eff_scope = raw_scope
            else:
                eff_scope = "project" if proj_key else ("global" if mapped_kind in CORE_MEMORY_KINDS else "global")

            note, _meta = self.save(
                txt,
                kind=mapped_kind,
                scope=eff_scope,
                project=proj_key,
                agent=str(row.get("agent") or ""),
                related_sources=row.get("related_sources") or [],
                tags=row.get("tags") or [],
                triggers=row.get("triggers") or [],
                entities=row.get("entities") or [],
                why=str(row.get("why") or ""),
                author=str(row.get("author") or default_author),
                pinned=row.get("pinned"),
                importance=row.get("importance"),
                expires_at=str(row.get("expires_at") or ""),
            )
            created.append(note.note_id)
        return created


def _is_controlled_prefix_policy(policy: Any) -> bool:
    if policy is None:
        return False
    try:
        from .context import PrefixACLPolicy
    except Exception:
        return False
    return isinstance(policy, PrefixACLPolicy) and (
        bool(policy.group_rules) or not bool(policy.allow_when_unconfigured)
    )


def _valid_acl_wiki_refs(refs: Sequence[str]) -> list[str]:
    return [
        r for r in refs
        if isinstance(r, str) and (r.startswith("sources/") or r.startswith("史料/") or "/" in r)
    ]


def check_note_access_for_vault(
    cfg: VaultConfig,
    policy: Any,
    principal: Any,
    note: MemoryNote,
    wiki_sources_fn: Callable[[str], Sequence[str]],
) -> bool:
    """Evaluate vault note ACL without letting unanchored notes or slashless wiki refs bypass deny rules."""
    controlled = _is_controlled_prefix_policy(policy)
    if note.related_sources:
        for ref in note.related_sources:
            if cfg.is_wiki_ref(ref):
                raw_refs = list(wiki_sources_fn(ref))
                if controlled:
                    valid_refs = _valid_acl_wiki_refs(raw_refs)
                    if not valid_refs:
                        if not policy.can_access_source(principal, ref):
                            return False
                        continue
                    if not policy.can_access_wiki(principal, ref, valid_refs):
                        return False
                elif not policy.can_access_wiki(principal, ref, raw_refs):
                    return False
            elif not policy.can_access_source(principal, ref):
                return False
        return True
    note_rel = f"{cfg.notes_dir}/{note.file_path.name}"
    if controlled:
        return bool(policy.can_access_source(principal, note_rel))
    return bool(policy.can_access_wiki(principal, note_rel, []))


class MemoryStore:
    """Thread-safe, FTS5-backed operational memory & errata store over ``<vault>/<notes_dir>/``."""

    def __init__(
        self,
        vault: Path | str,
        *,
        cfg: VaultConfig | None = None,
        scrub_fn: Callable[[str], str] | None = None,
    ):
        self.cfg = cfg if cfg is not None else VaultConfig.load(vault)
        self._scrub = scrub_fn or _default_memory_scrub
        self.engine = MemoryEngine(
            self.cfg.notes_root,
            flat_layout=True,
            vault_cfg=self.cfg,
            scrub_fn=self._scrub,
        )
        self._wiki_refs_cache: dict[str, tuple[int, tuple[str, ...]]] = {}

    def list_notes(self, *, status: str | None = "active", sort: str = "default") -> list[MemoryNote]:
        return self.engine.list_notes(status=status, sort=sort)

    def _wiki_page_sources(self, wiki_ref: str) -> tuple[str, ...]:
        """Frontmatter ``sources`` of a Layer-3 page (mtime-cached), used for ACL provenance inheritance."""
        rel = wiki_ref[len(self.cfg.wiki_prefix):] if wiki_ref.startswith(self.cfg.wiki_prefix) else wiki_ref
        if not rel or ".." in rel.split("/"):
            return ()
        path = self.cfg.wiki_root / rel
        try:
            st = path.stat()
        except OSError:
            return ()
        cached = self._wiki_refs_cache.get(wiki_ref)
        if cached is not None and cached[0] == st.st_mtime_ns:
            return cached[1]
        try:
            fm, _body = split_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
            refs = tuple(
                self.cfg.normalize_source_ref(r)
                for r in (parse_wiki_frontmatter(fm).get("sources") or ())
                if isinstance(r, str) and r.strip()
            )
        except OSError:
            refs = ()
        self._wiki_refs_cache[wiki_ref] = (st.st_mtime_ns, refs)
        return refs

    def can_access_note(self, policy, principal, note: MemoryNote) -> bool:
        return check_note_access_for_vault(self.cfg, policy, principal, note, self._wiki_page_sources)

    def remember(
        self,
        text: str,
        *,
        kind: str = "insight",
        related_sources: Sequence[str] | None = None,
        tags: Sequence[str] | None = None,
        triggers: Sequence[str] | None = None,
        entities: Sequence[str] | None = None,
        why: str = "",
        author: str = "agent",
        pinned: bool | None = None,
        importance: float | None = None,
        expires_at: str = "",
        occurred_start: str = "",
        occurred_end: str = "",
        note_id: str = "",
        supersedes: str = "",
        auto_merge: bool = True,
        auto_supersede: bool = False,
        guard_pinned_auto_supersede: bool = True,
        rejected_options: Sequence[str] | None = None,
        session_id: str = "",
        can_access_fn: Callable[[MemoryNote], bool] | None = None,
        can_write_sources_fn: Callable[[Sequence[str]], bool] | None = None,
    ) -> MemoryNote:
        note, _meta = self.engine.save(
            text,
            kind=kind,
            related_sources=related_sources,
            tags=tags,
            triggers=triggers,
            entities=entities,
            why=why,
            author=author,
            pinned=pinned,
            importance=importance,
            expires_at=expires_at,
            occurred_start=occurred_start,
            occurred_end=occurred_end,
            note_id=note_id,
            supersedes=supersedes,
            auto_merge=auto_merge,
            auto_supersede=auto_supersede,
            guard_pinned_auto_supersede=guard_pinned_auto_supersede,
            rejected_options=rejected_options,
            session_id=session_id,
            can_access_fn=can_access_fn,
            can_write_sources_fn=can_write_sources_fn,
        )
        return note

    def remember_with_meta(
        self,
        text: str,
        *,
        kind: str = "insight",
        related_sources: Sequence[str] | None = None,
        tags: Sequence[str] | None = None,
        triggers: Sequence[str] | None = None,
        entities: Sequence[str] | None = None,
        why: str = "",
        author: str = "agent",
        pinned: bool | None = None,
        importance: float | None = None,
        expires_at: str = "",
        occurred_start: str = "",
        occurred_end: str = "",
        note_id: str = "",
        supersedes: str = "",
        auto_merge: bool = True,
        auto_supersede: bool = False,
        guard_pinned_auto_supersede: bool = True,
        rejected_options: Sequence[str] | None = None,
        session_id: str = "",
        can_access_fn: Callable[[MemoryNote], bool] | None = None,
        can_write_sources_fn: Callable[[Sequence[str]], bool] | None = None,
    ) -> tuple[MemoryNote, dict[str, Any]]:
        return self.engine.save(
            text,
            kind=kind,
            related_sources=related_sources,
            tags=tags,
            triggers=triggers,
            entities=entities,
            why=why,
            author=author,
            pinned=pinned,
            importance=importance,
            expires_at=expires_at,
            occurred_start=occurred_start,
            occurred_end=occurred_end,
            note_id=note_id,
            supersedes=supersedes,
            auto_merge=auto_merge,
            auto_supersede=auto_supersede,
            guard_pinned_auto_supersede=guard_pinned_auto_supersede,
            rejected_options=rejected_options,
            session_id=session_id,
            can_access_fn=can_access_fn,
            can_write_sources_fn=can_write_sources_fn,
        )

    def recall(
        self,
        query: str = "",
        *,
        kind: str | None = None,
        tags: Sequence[str] | None = None,
        include_history: bool = False,
        as_of: str = "",
        time_from: str = "",
        time_to: str = "",
        temporal_boost: bool = True,
        limit: int = 12,
        policy=None,
        principal=None,
        record_access: bool = False,
    ) -> list[tuple[MemoryNote, float]]:
        hits = self.engine.recall(
            query,
            scope="vault",
            kind=kind,
            tags=tags,
            include_history=include_history,
            as_of=as_of,
            time_from=time_from,
            time_to=time_to,
            temporal_boost=temporal_boost,
            limit=limit * 2,
            record_access=record_access,
        )
        if policy is not None and principal is not None:
            hits = [(n, sc) for n, sc in hits if self.can_access_note(policy, principal, n)]
        return hits[:limit]

    def get_note(self, note_id: str) -> MemoryNote | None:
        return self.engine.get_note(note_id)

    def update_status(
        self,
        note_id: str,
        new_status: str,
        *,
        consolidated_into: str = "",
        superseded_by: str = "",
        reason: str = "",
        can_access_fn: Callable[[MemoryNote], bool] | None = None,
    ) -> bool:
        return self.engine.update_status(
            note_id,
            new_status,
            consolidated_into=consolidated_into,
            superseded_by=superseded_by,
            reason=reason,
            can_access_fn=can_access_fn,
        )

    def update_note(
        self,
        note_id: str,
        *,
        text: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        related_sources: Sequence[str] | None = None,
        tags: Sequence[str] | None = None,
        triggers: Sequence[str] | None = None,
        entities: Sequence[str] | None = None,
        why: str | None = None,
        pinned: bool | None = None,
        importance: float | None = None,
        expires_at: str | None = None,
        occurred_start: str | None = None,
        occurred_end: str | None = None,
    ) -> MemoryNote | None:
        return self.engine.update_note(
            note_id,
            text=text,
            kind=kind,
            status=status,
            related_sources=related_sources,
            tags=tags,
            triggers=triggers,
            entities=entities,
            why=why,
            pinned=pinned,
            importance=importance,
            expires_at=expires_at,
            occurred_start=occurred_start,
            occurred_end=occurred_end,
        )

    def delete_note(self, note_id: str) -> bool:
        return self.engine.delete_note(note_id)

    def match_for_context(
        self,
        *,
        weighted_tokens: dict[str, float],
        retrieved_sources: set[str],
        policy,
        principal,
        query: str = "",
        max_notes: int = 4,
    ) -> tuple[dict[str, list[MemoryNote]], list[MemoryNote]]:
        """Return ``(errata_by_source, standalone_notes)`` authorized for ``principal``."""
        active = self.list_notes(status="active")
        if not active:
            return {}, []

        errata_by_src: dict[str, list[MemoryNote]] = {}
        pinned_ids: set[str] = set()
        authorized: list[MemoryNote] = []

        for n in active:
            if not self.can_access_note(policy, principal, n):
                continue
            authorized.append(n)
            if n.kind == "errata" and n.related_sources:
                matched_srcs = [s for s in n.related_sources if s in retrieved_sources]
                if matched_srcs:
                    for ms in matched_srcs:
                        errata_by_src.setdefault(ms, []).append(n)
                    pinned_ids.add(n.note_id)

        scored_map: dict[str, tuple[float, MemoryNote]] = {}
        # 1) FTS5 + triggers + multi-signal recall when query is available
        if query.strip():
            for n, fts_sc in self.engine.recall(
                query,
                scope="vault",
                limit=max(12, max_notes * 3),
                record_access=False,
            ):
                if n.note_id in pinned_ids or not self.can_access_note(policy, principal, n):
                    continue
                boost = 1.5 if any(s in retrieved_sources for s in n.related_sources) else 0.0
                scored_map[n.note_id] = (fts_sc + boost, n)

        # 2) Blend weighted_tokens & source-anchored fallback so synonym/token matches also surface
        for n in authorized:
            if n.note_id in pinned_ids:
                continue
            tok_sc = sum(w for tok, w in weighted_tokens.items() if tok in n.tokens)
            src_hit = any(s in retrieved_sources for s in n.related_sources)
            if src_hit:
                tok_sc += 1.8
            if n.pinned:
                tok_sc += 0.9
            if n.note_id in scored_map:
                prev_sc, _ = scored_map[n.note_id]
                scored_map[n.note_id] = (max(prev_sc, tok_sc) + 0.25 * min(prev_sc, tok_sc), n)
            elif tok_sc >= 1.0 or (src_hit and tok_sc >= 0.8):
                scored_map[n.note_id] = (tok_sc, n)

        ranked = sorted(scored_map.values(), key=lambda x: (x[0], x[1].importance, x[1].note_id), reverse=True)
        standalone = [n for _, n in ranked[:max_notes]]
        return errata_by_src, standalone

    def import_json_items(self, items: Sequence[dict], *, default_author: str = "imported") -> list[str]:
        return self.engine.import_json_items(items, default_author=default_author)


_ERRATA_REQUIRED_COLUMNS = frozenset({
    "id",
    "file_path",
    "kind",
    "status",
    "author",
    "created_at",
    "updated_at",
    "expires_at",
    "related_sources_json",
    "text",
})


class ReadOnlyVaultErrataReader:
    """Lock-free, WAL-safe, read-only reader for vault Layer-4 active `errata` notes."""

    def __init__(
        self,
        *,
        max_cached_vaults: int = 64,
        open_cap: int = 4,
        scrub_fn: Callable[[str], str] | None = None,
    ):
        self._max_cached = max(4, int(max_cached_vaults))
        self._open_sem = threading.BoundedSemaphore(max(1, int(open_cap)))
        self._scrub = scrub_fn or _default_memory_scrub
        self._lock = threading.Lock()
        self._cache: OrderedDict[tuple[str, str, str], list[MemoryNote]] = OrderedDict()
        self._last_sig_by_vault: dict[tuple[str, str], tuple[str, str]] = {}
        self._wiki_refs_cache: dict[tuple[str, str], tuple[int, tuple[str, ...]]] = {}

    @staticmethod
    def _stat_six_tuple(db_path: Path) -> tuple[int, int, int, int, int, int] | None:
        wal_path = Path(f"{db_path}-wal")
        try:
            db_st = db_path.stat()
        except OSError:
            return None
        try:
            wal_st = wal_path.stat()
            wal_tup = (int(wal_st.st_mtime_ns), int(wal_st.st_size), int(wal_st.st_ino))
        except FileNotFoundError:
            wal_tup = (0, 0, 0)
        except OSError:
            return None
        return (int(db_st.st_mtime_ns), int(db_st.st_size), int(db_st.st_ino), *wal_tup)

    @staticmethod
    def _scan_signatures(notes_root: Path) -> tuple[str, str, list[Path]]:
        if not notes_root.is_dir():
            return "empty", "empty", []
        files: list[Path] = []
        sql_parts: list[str] = []
        cache_parts: list[str] = []
        for p in sorted(notes_root.glob("*.md")):
            try:
                if p.is_symlink() or not p.is_file() or p.name in _SYSTEM_MARKDOWN_FILES:
                    continue
                st = p.stat()
            except OSError:
                continue
            files.append(p)
            mtime_ns = int(st.st_mtime_ns)
            size = int(st.st_size)
            ino = int(st.st_ino)
            sql_parts.append(f"{p.name}:{mtime_ns}:{size}")
            cache_parts.append(f"{p.name}:{mtime_ns}:{size}:{ino}")
        sql_sig = hashlib.sha256("\n".join(sql_parts).encode("utf-8")).hexdigest() if sql_parts else "empty"
        cache_sig = hashlib.sha256("\n".join(cache_parts).encode("utf-8")).hexdigest() if cache_parts else "empty"
        return sql_sig, cache_sig, files

    def _parse_errata_from_markdown(self, cfg: VaultConfig, files: list[Path]) -> list[MemoryNote]:
        out: list[MemoryNote] = []
        for p in files:
            try:
                raw = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            fm, body = split_frontmatter(raw)
            meta = _parse_simple_note_frontmatter(fm) if fm else {}
            kind = str(meta.get("kind") or "insight").strip().lower()
            status = str(meta.get("status") or "active").strip().lower()
            if kind != "errata" or status != "active":
                continue
            clean_body = self._scrub(body.strip())
            if not clean_body:
                continue
            raw_srcs = meta.get("related_sources") or ()
            norm_srcs = tuple(
                cfg.normalize_memory_ref(self._scrub(str(s).strip()))
                for s in raw_srcs
                if str(s).strip()
            )
            nid = str(meta.get("id") or p.stem).strip() or p.stem
            created_at = str(meta.get("created_at") or "").strip()
            updated_at = str(meta.get("updated_at") or created_at).strip()
            out.append(
                MemoryNote(
                    note_id=nid,
                    kind="errata",
                    status="active",
                    author=self._scrub(str(meta.get("author") or "agent").strip())[:64] or "agent",
                    created_at=created_at,
                    related_sources=norm_srcs,
                    tags=(),
                    text=clean_body,
                    file_path=p,
                    tokens=frozenset(),
                    scope="vault",
                    updated_at=updated_at,
                    expires_at=str(meta.get("expires_at") or "").strip(),
                )
            )
        return out

    def _try_load_from_sqlite(self, cfg: VaultConfig, db_path: Path, sql_sig: str) -> list[MemoryNote] | None:
        if not db_path.is_file():
            return None
        for suffix in ("-wal", "-journal"):
            sidecar = Path(f"{db_path}{suffix}")
            try:
                if sidecar.exists() and sidecar.stat().st_size > 0:
                    return None
            except OSError:
                return None
        if not self._open_sem.acquire(timeout=0.05):
            return None
        try:
            pre_sig = self._stat_six_tuple(db_path)
            if pre_sig is None:
                return None
            uri = f"{db_path.resolve().as_uri()}?mode=ro&immutable=1"
            # Do NOT pass timeout or run PRAGMA busy_timeout on immutable=1 connections.
            con = sqlite3.connect(uri, uri=True, isolation_level=None)
            try:
                cols = {str(r[1]) for r in con.execute("PRAGMA table_info('memories')").fetchall()}
                if not _ERRATA_REQUIRED_COLUMNS.issubset(cols):
                    return None
                row = con.execute("SELECT value FROM meta WHERE key='last_sync_sig'").fetchone()
                if not row or str(row[0]) != sql_sig:
                    return None
                sql_rows = con.execute(
                    "SELECT id, file_path, author, created_at, updated_at, expires_at, "
                    "related_sources_json, text FROM memories WHERE kind='errata' AND status='active'"
                ).fetchall()
            finally:
                con.close()
            post_sig = self._stat_six_tuple(db_path)
            if post_sig != pre_sig:
                return None
            notes: list[MemoryNote] = []
            for nid, fp_s, author, created_at, updated_at, expires_at, srcs_json, text in sql_rows:
                clean_text = self._scrub(str(text or "").strip())
                if not clean_text:
                    continue
                try:
                    raw_srcs = json.loads(srcs_json or "[]")
                    if not isinstance(raw_srcs, list):
                        raw_srcs = []
                except ValueError:
                    raw_srcs = []
                norm_srcs = tuple(
                    cfg.normalize_memory_ref(self._scrub(str(s).strip()))
                    for s in raw_srcs
                    if str(s).strip()
                )
                notes.append(
                    MemoryNote(
                        note_id=str(nid),
                        kind="errata",
                        status="active",
                        author=self._scrub(str(author or "agent").strip())[:64] or "agent",
                        created_at=str(created_at or ""),
                        related_sources=norm_srcs,
                        tags=(),
                        text=clean_text,
                        file_path=Path(str(fp_s)) if fp_s else (cfg.notes_root / f"{nid}.md"),
                        tokens=frozenset(),
                        scope="vault",
                        updated_at=str(updated_at or created_at or ""),
                        expires_at=str(expires_at or ""),
                    )
                )
            return notes
        except (sqlite3.Error, OSError):
            return None
        finally:
            self._open_sem.release()

    def _load_raw_active_errata(self, cfg: VaultConfig) -> list[MemoryNote]:
        notes_root = cfg.notes_root
        sql_sig, cache_sig, files = self._scan_signatures(notes_root)
        if not files:
            return []
        vault_key = (str(cfg.root), cfg.notes_dir)
        cache_key = (vault_key[0], vault_key[1], cache_sig)
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is not None:
                self._cache.move_to_end(cache_key)
                return list(cached)
            prev = self._last_sig_by_vault.get(vault_key)
            inode_swapped = bool(prev is not None and prev[0] == sql_sig and prev[1] != cache_sig)

        db_path = notes_root / ".index" / "memory.sqlite"
        notes = None if inode_swapped else self._try_load_from_sqlite(cfg, db_path, sql_sig)
        if notes is None:
            notes = self._parse_errata_from_markdown(cfg, files)

        with self._lock:
            if len(self._last_sig_by_vault) > self._max_cached * 2:
                self._last_sig_by_vault.clear()
            self._last_sig_by_vault[vault_key] = (sql_sig, cache_sig)
            self._cache[cache_key] = list(notes)
            self._cache.move_to_end(cache_key)
            while len(self._cache) > self._max_cached:
                self._cache.popitem(last=False)
        return notes

    def _wiki_page_sources(self, cfg: VaultConfig, wiki_ref: str) -> tuple[str, ...]:
        rel = wiki_ref[len(cfg.wiki_prefix):] if wiki_ref.startswith(cfg.wiki_prefix) else wiki_ref
        if not rel or ".." in rel.split("/"):
            return ()
        path = cfg.wiki_root / rel
        try:
            st = path.stat()
        except OSError:
            return ()
        ckey = (str(cfg.root), wiki_ref)
        with self._lock:
            cached = self._wiki_refs_cache.get(ckey)
            if cached is not None and cached[0] == st.st_mtime_ns:
                return cached[1]
        try:
            fm, _body = split_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
            refs = tuple(
                cfg.normalize_source_ref(r)
                for r in (parse_wiki_frontmatter(fm).get("sources") or ())
                if isinstance(r, str) and r.strip()
            )
        except OSError:
            refs = ()
        with self._lock:
            if len(self._wiki_refs_cache) >= 4096:
                self._wiki_refs_cache.clear()
            self._wiki_refs_cache[ckey] = (st.st_mtime_ns, refs)
        return refs

    def _authorized_active_errata(
        self,
        cfg: VaultConfig,
        policy: Any,
        principal: Any,
    ) -> list[MemoryNote]:
        if cfg.acl_rules and (principal is None or not getattr(principal, "groups", ())):
            return []
        raw = self._load_raw_active_errata(cfg)
        if not raw:
            return []
        now = _utc_now()
        out: list[MemoryNote] = []
        for n in raw:
            if _is_expired(n.expires_at, now):
                continue
            if policy is not None and principal is not None:
                if not check_note_access_for_vault(
                    cfg, policy, principal, n, lambda ref: self._wiki_page_sources(cfg, ref)
                ):
                    continue
            out.append(n)
        return out

    def match_errata_for_sources(
        self,
        *,
        cfg: VaultConfig,
        retrieved_sources: set[str],
        policy: Any,
        principal: Any,
    ) -> dict[str, list[MemoryNote]]:
        if not retrieved_sources:
            return {}
        out: dict[str, list[MemoryNote]] = {}
        for n in self._authorized_active_errata(cfg, policy, principal):
            if not n.related_sources:
                continue
            for src in n.related_sources:
                if src in retrieved_sources:
                    out.setdefault(src, []).append(n)
        return out

    def count_active_errata(
        self,
        cfg: VaultConfig,
        *,
        policy: Any = None,
        principal: Any = None,
    ) -> int:
        return len(self._authorized_active_errata(cfg, policy, principal))
