"""Vault configuration & bilingual directory layout auto-detection.

Supports both English (`sources/ mirrors/ wiki/ index.md log.md`) and
Chinese (`史料/ 史料_md/ 知识库/ 目录.md 日志.md`) three-layer LLM Wiki vaults
out of the box, with optional overrides via ``vault.json`` or ``.vault.json``.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .state_lock import file_lock, replace_with_retry

VALID_LLM_EGRESS = frozenset({"", "allow", "only_local", "forbid"})
VALID_REDACTION_STATES = frozenset({"idle", "pending", "pending_cleanup", "complete", "failed"})
VALID_ENRICH_PROFILES = frozenset({"vlm_guarded", "tiered_http", "skeleton_only"})
DEFAULT_ENRICH_PROFILE = "vlm_guarded"
DEFAULT_ENRICH_FULL_REBUILD_MIN_INTERVAL_SEC = 300

LAYOUT_PRESETS: dict[str, dict[str, str]] = {
    "en": {
        "sources_dir": "sources",
        "mirrors_dir": "mirrors",
        "wiki_dir": "wiki",
        "notes_dir": "notes",
        "catalog_file": "index.md",
        "log_file": "log.md",
    },
    "zh": {
        "sources_dir": "史料",
        "mirrors_dir": "史料_md",
        "wiki_dir": "知识库",
        "notes_dir": "记忆",
        "catalog_file": "目录.md",
        "log_file": "日志.md",
    },
}

DEFAULT_MAX_DOC_BYTES = 2 * 1024 * 1024  # 2 MiB (plain text & derived Markdown mirrors)
DEFAULT_MAX_SOURCE_BYTES = 50 * 1024 * 1024  # 50 MiB (rich binary docs: PDF/PPTX/DOCX/XLSX)


def validate_external_source_path(vault_root: Path, source_path: Path) -> None:
    """Ensure an external read-only source root never equals, contains, or nests inside the vault workspace."""
    v = vault_root.expanduser().resolve()
    s = source_path.expanduser().resolve()
    if s == v or v in s.parents or s in v.parents:
        raise ValueError(
            f"External source directory '{s}' must not equal, contain, or be inside vault workspace '{v}'"
        )


@dataclass(frozen=True)
class VaultConfig:
    root: Path
    name: str
    layout: str = "en"
    sources_dir: str = "sources"
    sources_path: Path | None = None
    source_mounts: tuple[tuple[str, Path], ...] = ()
    invalid_mounts: tuple[tuple[str, str, str], ...] = ()
    mirrors_dir: str = "mirrors"
    wiki_dir: str = "wiki"
    notes_dir: str = "notes"
    catalog_file: str = "index.md"
    log_file: str = "log.md"
    index_subdir: str = ".index"
    max_doc_bytes: int = DEFAULT_MAX_DOC_BYTES
    max_source_bytes: int = DEFAULT_MAX_SOURCE_BYTES
    sensitive: bool = False
    llm_egress: str = ""
    redaction_epoch: int = 0
    redaction_state: str = "idle"
    last_compiled_redaction_epoch: int = 0
    exclude_patterns: tuple[str, ...] = ()
    compile_exclude_patterns: tuple[str, ...] = ()
    compile_include_patterns: tuple[str, ...] = ()
    compile_skip_csv: bool = True
    compile_project_rollup: bool = True
    compile_skip_csv_explicit: bool = False
    compile_project_rollup_explicit: bool = False
    compile_workers: int = 4
    compile_max_tokens: int = 4096
    compile_disable_thinking: bool = False
    ocr_image_dirs: frozenset[str] = field(default_factory=frozenset)
    enrich_profile: str = DEFAULT_ENRICH_PROFILE
    max_pdf_scan_pages: int = 200
    enrich_full_rebuild_min_interval_sec: int = DEFAULT_ENRICH_FULL_REBUILD_MIN_INTERVAL_SEC
    anchor_terms: tuple[str, ...] = ()
    acl_rules: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    domain_profile: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, vault_path: Path | str, *, strict: bool = False) -> VaultConfig:
        root = Path(vault_path).expanduser().resolve()
        raw_cfg: dict = {}
        for cfg_name in ("vault.json", ".vault.json"):
            p = root / cfg_name
            try:
                st = os.lstat(p)
            except FileNotFoundError:
                continue
            except OSError:
                if strict:
                    raise
                continue
            # First existing config file wins; never fall back to .vault.json in strict mode.
            if strict and not p.is_file():
                raise ValueError(f"Vault config '{p}' is not a regular file")
            try:
                raw_text = p.read_text(encoding="utf-8")
                loaded = json.loads(raw_text)
            except (OSError, ValueError):
                if strict:
                    raise
                continue
            if not isinstance(loaded, dict):
                if strict:
                    raise ValueError(f"Vault config '{p}' must contain a JSON object")
                continue
            raw_cfg = loaded
            break

        declared_layout = str(raw_cfg.get("layout") or "").strip().lower()
        if declared_layout in LAYOUT_PRESETS:
            layout = declared_layout
        elif (root / "史料").is_dir() or (root / "史料_md").is_dir() or (root / "知识库").is_dir():
            layout = "zh"
        else:
            layout = "en"

        preset = LAYOUT_PRESETS[layout]

        def _parse_rel_dir(field_name: str, default_val: str) -> str:
            raw_val = raw_cfg.get(field_name)
            if strict and raw_val is not None:
                if not isinstance(raw_val, str):
                    raise ValueError(f"Vault config field '{field_name}' must be a string")
                stripped = raw_val.strip()
                if not stripped:
                    raise ValueError(f"Vault config field '{field_name}' must not be empty")
                norm = stripped.replace("\\", "/")
                if norm.startswith("/") or ".." in norm.split("/") or (len(norm) >= 2 and norm[1] == ":"):
                    raise ValueError(f"Vault config field '{field_name}' must be a safe relative path")
                return norm.strip("/")
            return str(raw_val or default_val).strip("/")

        sources_dir = _parse_rel_dir("sources_dir", preset["sources_dir"])
        mirrors_dir = _parse_rel_dir("mirrors_dir", preset["mirrors_dir"])
        wiki_dir = _parse_rel_dir("wiki_dir", preset["wiki_dir"])
        notes_dir = _parse_rel_dir("notes_dir", preset["notes_dir"])
        catalog_file = _parse_rel_dir("catalog_file", preset["catalog_file"])
        log_file = _parse_rel_dir("log_file", preset["log_file"])

        name = str(raw_cfg.get("name") or root.name or "vault").strip()
        max_bytes = int(raw_cfg.get("max_doc_bytes") or DEFAULT_MAX_DOC_BYTES)
        raw_max_src = raw_cfg.get("max_source_bytes")
        max_src_bytes = int(raw_max_src) if raw_max_src else max(DEFAULT_MAX_SOURCE_BYTES, max_bytes)
        if strict and "sensitive" in raw_cfg and not isinstance(raw_cfg["sensitive"], bool):
            raise ValueError("Vault config field 'sensitive' must be a boolean")
        sensitive = bool(raw_cfg.get("sensitive") is True)

        raw_egress = raw_cfg.get("llm_egress")
        if strict and raw_egress is not None:
            if not isinstance(raw_egress, str):
                raise ValueError("Vault config field 'llm_egress' must be a string")
            llm_egress = raw_egress.strip().lower()
            if llm_egress not in VALID_LLM_EGRESS:
                raise ValueError(
                    f"Vault config field 'llm_egress' must be one of {sorted(VALID_LLM_EGRESS)}, got '{llm_egress}'"
                )
        else:
            cand_egress = str(raw_egress or "").strip().lower() if isinstance(raw_egress, str) else ""
            llm_egress = cand_egress if cand_egress in VALID_LLM_EGRESS else ""

        def _parse_nonneg_int(field_name: str, default_val: int = 0) -> int:
            raw_int = raw_cfg.get(field_name)
            if raw_int is None:
                return default_val
            if strict and (isinstance(raw_int, bool) or not isinstance(raw_int, int) or raw_int < 0):
                raise ValueError(f"Vault config field '{field_name}' must be a non-negative integer")
            try:
                if isinstance(raw_int, bool):
                    return default_val
                return max(0, int(raw_int))
            except (TypeError, ValueError):
                return default_val

        redaction_epoch = _parse_nonneg_int("redaction_epoch", 0)
        last_compiled_redaction_epoch = _parse_nonneg_int("last_compiled_redaction_epoch", 0)

        raw_red_state = raw_cfg.get("redaction_state")
        if strict and raw_red_state is not None:
            if not isinstance(raw_red_state, str):
                raise ValueError("Vault config field 'redaction_state' must be a string")
            redaction_state = raw_red_state.strip().lower()
            if redaction_state not in VALID_REDACTION_STATES:
                raise ValueError(
                    f"Vault config field 'redaction_state' must be one of {sorted(VALID_REDACTION_STATES)}, got '{redaction_state}'"
                )
        else:
            cand_rs = str(raw_red_state or "idle").strip().lower() if isinstance(raw_red_state, str) else "idle"
            redaction_state = cand_rs if cand_rs in VALID_REDACTION_STATES else "idle"

        excl_raw = raw_cfg.get("exclude_patterns") or ()
        exclude_patterns = tuple(
            str(x).strip() for x in excl_raw if isinstance(x, str) and str(x).strip()
        )

        cmp_excl_raw = raw_cfg.get("compile_exclude_patterns") or ()
        compile_exclude_patterns = tuple(
            str(x).strip() for x in cmp_excl_raw if isinstance(x, str) and str(x).strip()
        )

        cmp_incl_raw = raw_cfg.get("compile_include_patterns") or ()
        compile_include_patterns = tuple(
            str(x).strip() for x in cmp_incl_raw if isinstance(x, str) and str(x).strip()
        )
        raw_skip_csv = raw_cfg.get("compile_skip_csv")
        compile_skip_csv_explicit = isinstance(raw_skip_csv, bool)
        compile_skip_csv = raw_skip_csv if compile_skip_csv_explicit else True

        raw_project_rollup = raw_cfg.get("compile_project_rollup")
        compile_project_rollup_explicit = isinstance(raw_project_rollup, bool)
        compile_project_rollup = raw_project_rollup if compile_project_rollup_explicit else True
        compile_workers = max(1, min(16, int(raw_cfg.get("compile_workers") or 4)))
        compile_max_tokens = max(256, min(16384, int(raw_cfg.get("compile_max_tokens") or 4096)))
        compile_disable_thinking = bool(raw_cfg.get("compile_disable_thinking") is True)

        ocr_dirs_raw = raw_cfg.get("ocr_image_dirs") or ()
        ocr_image_dirs = frozenset(
            str(x).strip().strip("/") for x in ocr_dirs_raw if isinstance(x, str) and str(x).strip()
        )

        raw_enrich_profile = raw_cfg.get("enrich_profile")
        if strict and raw_enrich_profile is not None:
            if not isinstance(raw_enrich_profile, str):
                raise ValueError("Vault config field 'enrich_profile' must be a string")
            enrich_profile = raw_enrich_profile.strip().lower()
            if enrich_profile not in VALID_ENRICH_PROFILES:
                raise ValueError(
                    f"Vault config field 'enrich_profile' must be one of {sorted(VALID_ENRICH_PROFILES)}, got '{enrich_profile}'"
                )
        else:
            cand_ep = str(raw_enrich_profile or DEFAULT_ENRICH_PROFILE).strip().lower() if isinstance(raw_enrich_profile, str) else DEFAULT_ENRICH_PROFILE
            enrich_profile = cand_ep if cand_ep in VALID_ENRICH_PROFILES else DEFAULT_ENRICH_PROFILE

        raw_scan_cap = raw_cfg.get("max_pdf_scan_pages")
        if raw_scan_cap is None:
            max_pdf_scan_pages = 200
        elif strict and (isinstance(raw_scan_cap, bool) or not isinstance(raw_scan_cap, int) or raw_scan_cap < 1):
            raise ValueError("Vault config field 'max_pdf_scan_pages' must be a positive integer")
        else:
            try:
                max_pdf_scan_pages = max(1, min(500, int(raw_scan_cap))) if not isinstance(raw_scan_cap, bool) else 200
            except (TypeError, ValueError):
                max_pdf_scan_pages = 200

        raw_rebuild_iv = raw_cfg.get("enrich_full_rebuild_min_interval_sec")
        if raw_rebuild_iv is None:
            enrich_full_rebuild_min_interval_sec = DEFAULT_ENRICH_FULL_REBUILD_MIN_INTERVAL_SEC
        elif strict and (isinstance(raw_rebuild_iv, bool) or not isinstance(raw_rebuild_iv, int) or raw_rebuild_iv < 0):
            raise ValueError("Vault config field 'enrich_full_rebuild_min_interval_sec' must be a non-negative integer")
        else:
            try:
                enrich_full_rebuild_min_interval_sec = (
                    max(0, min(86400, int(raw_rebuild_iv))) if not isinstance(raw_rebuild_iv, bool) else DEFAULT_ENRICH_FULL_REBUILD_MIN_INTERVAL_SEC
                )
            except (TypeError, ValueError):
                enrich_full_rebuild_min_interval_sec = DEFAULT_ENRICH_FULL_REBUILD_MIN_INTERVAL_SEC

        anchors_raw = raw_cfg.get("anchor_terms") or ()
        anchor_terms = tuple(
            str(x).strip() for x in anchors_raw if isinstance(x, str) and len(str(x).strip()) >= 2
        )

        acl_raw = raw_cfg.get("acl")
        if strict and acl_raw is not None:
            if not isinstance(acl_raw, dict):
                raise ValueError("Vault config field 'acl' must be an object")
            validated_acl: dict[str, dict[str, list[str]]] = {}
            for grp, rule in acl_raw.items():
                if not isinstance(grp, str) or not grp.strip():
                    raise ValueError("Vault config 'acl' group keys must be non-empty strings")
                if not isinstance(rule, dict):
                    raise ValueError(f"Vault config 'acl.{grp}' must be an object")
                clean_rule: dict[str, list[str]] = {}
                for rkey in ("allow", "deny"):
                    if rkey in rule and rule[rkey] is not None:
                        rvals = rule[rkey]
                        if not isinstance(rvals, list) or not all(isinstance(x, str) for x in rvals):
                            raise ValueError(f"Vault config 'acl.{grp}.{rkey}' must be a list of strings")
                        clean_rule[rkey] = list(rvals)
                validated_acl[grp] = clean_rule
            acl_rules = validated_acl
        else:
            acl_rules = dict(acl_raw) if isinstance(acl_raw, dict) else {}

        raw_dp = raw_cfg.get("domain_profile")
        domain_profile = normalize_domain_profile(raw_dp) if isinstance(raw_dp, dict) else {}

        raw_sources_path = str(raw_cfg.get("sources_path") or "").strip()
        sources_path: Path | None = None
        if raw_sources_path:
            p_sp = Path(raw_sources_path).expanduser()
            sources_path = (p_sp if p_sp.is_absolute() else (root / p_sp)).resolve()
            validate_external_source_path(root, sources_path)

        raw_mounts = raw_cfg.get("source_mounts")
        parsed_mounts: list[tuple[str, Path]] = []
        invalid_mounts_list: list[tuple[str, str, str]] = []
        seen_mount_keys: set[str] = set()
        if isinstance(raw_mounts, dict):
            for mk, mv in sorted(raw_mounts.items(), key=lambda kv: (str(kv[0]).strip().strip("/").lower(), str(kv[0]))):
                mname = str(mk).strip().strip("/").replace("\\", "/")
                mval = str(mv or "").strip()
                if not mname or not mval or "/" in mname or mname in {".", ".."} or ".." in mname:
                    invalid_mounts_list.append((str(mk), mval, "invalid mount name or empty path"))
                    continue
                norm_key = mname.lower()
                if norm_key in seen_mount_keys:
                    invalid_mounts_list.append((str(mk), mval, f"duplicate normalized mount name '{mname}'"))
                    continue
                p_mv = Path(mval).expanduser()
                mpath = (p_mv if p_mv.is_absolute() else (root / p_mv)).resolve()
                try:
                    validate_external_source_path(root, mpath)
                except ValueError as exc:
                    invalid_mounts_list.append((mname, mval, str(exc)))
                    continue
                seen_mount_keys.add(norm_key)
                parsed_mounts.append((mname, mpath))
        source_mounts = tuple(parsed_mounts)
        invalid_mounts = tuple(invalid_mounts_list)

        return cls(
            root=root,
            name=name,
            layout=layout,
            sources_dir=sources_dir,
            sources_path=sources_path,
            source_mounts=source_mounts,
            invalid_mounts=invalid_mounts,
            mirrors_dir=mirrors_dir,
            wiki_dir=wiki_dir,
            notes_dir=notes_dir,
            catalog_file=catalog_file,
            log_file=log_file,
            max_doc_bytes=max_bytes,
            max_source_bytes=max_src_bytes,
            sensitive=sensitive,
            llm_egress=llm_egress,
            redaction_epoch=redaction_epoch,
            redaction_state=redaction_state,
            last_compiled_redaction_epoch=last_compiled_redaction_epoch,
            exclude_patterns=exclude_patterns,
            compile_exclude_patterns=compile_exclude_patterns,
            compile_include_patterns=compile_include_patterns,
            compile_skip_csv=compile_skip_csv,
            compile_project_rollup=compile_project_rollup,
            compile_skip_csv_explicit=compile_skip_csv_explicit,
            compile_project_rollup_explicit=compile_project_rollup_explicit,
            compile_workers=compile_workers,
            compile_max_tokens=compile_max_tokens,
            compile_disable_thinking=compile_disable_thinking,
            ocr_image_dirs=ocr_image_dirs,
            enrich_profile=enrich_profile,
            max_pdf_scan_pages=max_pdf_scan_pages,
            enrich_full_rebuild_min_interval_sec=enrich_full_rebuild_min_interval_sec,
            anchor_terms=anchor_terms,
            acl_rules=acl_rules,
            domain_profile=domain_profile,
        )

    @property
    def is_external_sources(self) -> bool:
        return self.sources_path is not None or bool(self.source_mounts)

    @property
    def storage_mode(self) -> str:
        return "managed" if self.sources_path is not None else "in_place"

    @property
    def sources_root(self) -> Path:
        if self.sources_path is not None:
            return self.sources_path
        return self.root / self.sources_dir

    def iter_source_roots(self) -> list[tuple[str, Path]]:
        """Yield ``(mount_prefix, directory)`` pairs across the primary source root and all extra mounts."""
        roots: list[tuple[str, Path]] = [("", self.sources_root)]
        for mname, mpath in self.source_mounts:
            roots.append((mname, mpath))
        return roots

    def resolve_source_rel(self, rel: str) -> tuple[Path, Path] | None:
        """Resolve an already-prefix-stripped source relative path safely to ``(file_path, jail_root)``."""
        clean_rel = (rel or "").strip().replace("\\", "/").lstrip("/")
        if not clean_rel or ".." in clean_rel.split("/"):
            return None
        for mname, mpath in self.source_mounts:
            pfx = f"{mname}/"
            if clean_rel.startswith(pfx):
                sub = clean_rel[len(pfx):]
                if not sub:
                    return None
                jail = mpath.resolve()
                unres = jail / sub
                if unres.is_symlink():
                    return None
                cand = unres.resolve()
                if jail in cand.parents:
                    return (cand, jail)
                return None
        jail = self.sources_root.resolve()
        unres = jail / clean_rel
        if unres.is_symlink():
            return None
        cand = unres.resolve()
        if jail in cand.parents:
            return (cand, jail)
        return None

    def resolve_source_file(self, rel_or_ref: str) -> tuple[Path, Path] | None:
        """Resolve a logical source ref (prefixed with ``sources/`` or ``史料/``) safely to ``(file_path, jail_root)``."""
        return self.resolve_source_rel(self.strip_source_prefix(rel_or_ref))

    @property
    def mirrors_root(self) -> Path:
        return self.root / self.mirrors_dir

    @property
    def wiki_root(self) -> Path:
        return self.root / self.wiki_dir

    @property
    def notes_root(self) -> Path:
        return self.root / self.notes_dir

    @property
    def index_root(self) -> Path:
        return self.mirrors_root / self.index_subdir

    @property
    def catalog_path(self) -> Path:
        return self.root / self.catalog_file

    @property
    def log_path(self) -> Path:
        return self.root / self.log_file

    @property
    def synonyms_path(self) -> Path:
        return self.root / "synonyms.json"

    @property
    def source_prefix(self) -> str:
        return f"{self.sources_dir}/"

    @property
    def mirror_prefix(self) -> str:
        return f"{self.mirrors_dir}/"

    @property
    def wiki_prefix(self) -> str:
        return f"{self.wiki_dir}/"

    def is_source_ref(self, ref: str) -> bool:
        if not isinstance(ref, str):
            return False
        return ref.startswith(self.source_prefix) or ref.startswith("sources/") or ref.startswith("史料/")

    def is_wiki_ref(self, ref: str) -> bool:
        if not isinstance(ref, str):
            return False
        s = ref.strip().replace("\\", "/")
        return s.startswith(self.wiki_prefix) or s.startswith("wiki/") or s.startswith("知识库/")

    def normalize_memory_ref(self, ref: str) -> str:
        """Normalize a Layer-4 memory anchor: Layer-3 wiki pages stay wiki refs, all else is a source ref."""
        s = ref.strip().replace("\\", "/")
        if self.is_wiki_ref(s):
            for pfx in (self.wiki_prefix, "wiki/", "知识库/"):
                if s.startswith(pfx):
                    return self.wiki_prefix + s[len(pfx):]
        return self.normalize_source_ref(s)

    def normalize_source_ref(self, ref: str) -> str:
        s = ref.strip().replace("\\", "/")
        for pfx in (self.source_prefix, "sources/", "史料/"):
            if s.startswith(pfx):
                return self.source_prefix + s[len(pfx):]
        return self.source_prefix + s.lstrip("/")

    def strip_source_prefix(self, ref: str) -> str:
        s = ref.strip().replace("\\", "/")
        for pfx in (self.source_prefix, "sources/", "史料/"):
            if s.startswith(pfx):
                return s[len(pfx):]
        return s.lstrip("/")

    def strip_mirror_prefix(self, ref: str) -> str:
        s = ref.strip().replace("\\", "/")
        for pfx in (self.mirror_prefix, "mirrors/", "史料_md/"):
            if s.startswith(pfx):
                return s[len(pfx):]
        return s.lstrip("/")

    def config_signature_dict(self) -> dict:
        return {
            "layout": self.layout,
            "sources_dir": self.sources_dir,
            "mirrors_dir": self.mirrors_dir,
            "wiki_dir": self.wiki_dir,
            "max_doc_bytes": self.max_doc_bytes,
            "max_source_bytes": self.max_source_bytes,
            "exclude_patterns": list(self.exclude_patterns),
            "ocr_image_dirs": sorted(self.ocr_image_dirs),
        }


def normalize_domain_profile(raw: Any, *, preserve_meta: bool = True) -> dict[str, Any]:
    """Normalize and length-clamp a Vault domain profile dict."""
    if not isinstance(raw, dict):
        return {}
    domain = " ".join(str(raw.get("domain") or "").split()).strip()[:80]
    hints_raw = raw.get("entity_hints") or ()
    entity_hints: list[str] = []
    if isinstance(hints_raw, (list, tuple)):
        seen_h: set[str] = set()
        for item in hints_raw:
            clean_h = " ".join(str(item or "").split()).strip()[:36]
            if clean_h and clean_h.lower() not in seen_h:
                seen_h.add(clean_h.lower())
                entity_hints.append(clean_h)
            if len(entity_hints) >= 6:
                break
    query_tips = " ".join(str(raw.get("query_tips") or "").split()).strip()[:80]
    exclusion_hint = " ".join(str(raw.get("exclusion_hint") or "").split()).strip()[:30]
    if not domain and not entity_hints and not query_tips and not exclusion_hint:
        return {}

    out: dict[str, Any] = {
        "domain": domain,
        "entity_hints": entity_hints,
        "query_tips": query_tips,
        "exclusion_hint": exclusion_hint,
    }
    if preserve_meta:
        src = str(raw.get("source") or "").strip().lower()
        if src in {"auto", "manual"}:
            out["source"] = src
        if "locked" in raw:
            out["locked"] = bool(raw.get("locked") is True)
        if raw.get("fingerprint"):
            out["fingerprint"] = str(raw["fingerprint"])[:64]
        top_dirs = raw.get("top_dirs_at_gen")
        if isinstance(top_dirs, (list, tuple)):
            out["top_dirs_at_gen"] = [str(x).strip() for x in top_dirs if str(x).strip()][:50]
        if "doc_count_at_gen" in raw:
            try:
                out["doc_count_at_gen"] = max(0, int(raw["doc_count_at_gen"]))
            except (TypeError, ValueError):
                pass
        if "wiki_count_at_gen" in raw:
            try:
                out["wiki_count_at_gen"] = max(0, int(raw["wiki_count_at_gen"]))
            except (TypeError, ValueError):
                pass
        if raw.get("updated_at"):
            out["updated_at"] = str(raw["updated_at"])[:40]
    return out


def compute_vault_policy_key(vault_path: Path | str, cfg: VaultConfig) -> tuple[int, int, int, str]:
    """Compute a fail-closed policy fingerprint over the first existing config file and effective policy fields."""
    root = Path(vault_path).expanduser().resolve()
    mtime_ns = 0
    size = 0
    ino = 0
    for cfg_name in ("vault.json", ".vault.json"):
        p = root / cfg_name
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            continue
        # Propagate PermissionError / unexpected OSError so callers fail closed.
        mtime_ns = int(st.st_mtime_ns)
        size = int(st.st_size)
        ino = int(st.st_ino)
        break
    payload = {
        "sensitive": bool(cfg.sensitive),
        "acl_rules": cfg.acl_rules,
        "exclude_patterns": list(cfg.exclude_patterns),
        "notes_dir": cfg.notes_dir,
        "sources_dir": cfg.sources_dir,
        "wiki_dir": cfg.wiki_dir,
        "mirrors_dir": cfg.mirrors_dir,
        "llm_egress": cfg.llm_egress,
        "redaction_epoch": int(cfg.redaction_epoch),
        "redaction_state": str(cfg.redaction_state or "idle"),
        "last_compiled_redaction_epoch": int(cfg.last_compiled_redaction_epoch),
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return (mtime_ns, size, ino, digest)


def is_private_vault(
    cfg: VaultConfig,
    *,
    vault_id: str = "",
    config_dir: Path | str | None = None,
) -> bool:
    """Return True when a vault is opt-in private by config, egress policy, or privacy registry."""
    from .gateway import RESTRICTED_EGRESS, resolve_vault_llm_egress
    from .memory import is_vault_private

    sensitive = bool(getattr(cfg, "sensitive", False))
    if sensitive:
        return True
    eff_egress = resolve_vault_llm_egress(getattr(cfg, "llm_egress", ""), vault_sensitive=sensitive)
    if eff_egress in RESTRICTED_EGRESS:
        return True
    raw_root = getattr(cfg, "root", "")
    return bool(is_vault_private(vault_id, config_dir=config_dir, vault_path=str(raw_root) if raw_root else ""))


def assert_vault_llm_allowed(
    cfg: VaultConfig,
    base_url: str | None = "",
    *,
    vault_id: str = "",
    config_dir: Path | str | None = None,
) -> None:
    """Enforce vault LLM egress rules fail-closed (never skips empty `base_url` when restricted)."""
    from .gateway import resolve_vault_llm_egress
    from .memory import is_vault_private
    from .net import is_local_llm_url

    eff_egress = resolve_vault_llm_egress(cfg.llm_egress, vault_sensitive=bool(cfg.sensitive))
    if eff_egress == "forbid":
        raise PermissionError(
            f"Vault '{cfg.name}' forbids all LLM calls (llm_egress=forbid)."
        )
    priv_by_policy = bool(
        is_vault_private(vault_id, config_dir=config_dir, vault_path=str(cfg.root), fail_closed=True)
    )
    if eff_egress == "only_local" or priv_by_policy:
        resolved_url = str(base_url or "").strip()
        if not resolved_url or not is_local_llm_url(resolved_url):
            raise PermissionError(
                f"Vault '{cfg.name}' restricts LLM egress to local loopback endpoints only; "
                f"got '{resolved_url or '<empty>'}'."
            )


def load_domain_profile(vault_path: Path | str) -> dict[str, Any]:
    return dict(VaultConfig.load(vault_path).domain_profile)


def save_domain_profile(vault_path: Path | str, profile: dict[str, Any]) -> dict[str, Any]:
    """Atomically persist `domain_profile` into `vault.json` (or `.vault.json`) without dropping keys."""
    root = Path(vault_path).expanduser().resolve()
    norm = normalize_domain_profile(profile)
    with file_lock(root / ".vault.lock", blocking=True):
        cfg_path = root / "vault.json"
        if not cfg_path.is_file() and (root / ".vault.json").is_file():
            cfg_path = root / ".vault.json"
        raw_cfg: dict[str, Any] = {}
        if cfg_path.is_file():
            try:
                loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw_cfg = loaded
            except (OSError, ValueError):
                raw_cfg = {}
        if norm:
            raw_cfg["domain_profile"] = norm
        else:
            raw_cfg.pop("domain_profile", None)
        tmp = cfg_path.with_name(f".{cfg_path.name}.tmp-{os.getpid()}")
        tmp.write_text(json.dumps(raw_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        replace_with_retry(tmp, cfg_path)
    return norm


def format_domain_profile(profile: dict[str, Any], *, layout: str = "zh") -> str:
    """Format a compact, ACL-safe domain profile summary for MCP instructions / tool descriptions."""
    norm = normalize_domain_profile(profile, preserve_meta=False)
    domain = str(norm.get("domain") or "").strip()
    if not domain:
        return ""
    hints = [str(x).strip() for x in (norm.get("entity_hints") or ()) if str(x).strip()][:5]
    tips = str(norm.get("query_tips") or "").strip()
    if layout == "zh":
        parts = [f"行业领域：{domain}"]
        if hints:
            parts.append(f"核心实体：{' / '.join(hints)}")
        if tips:
            parts.append(f"提词建议：{tips}")
        text = "；".join(parts)
        if len(text) > 180:
            text = text[:179].rstrip("；、 ") + "…"
        return text
    parts = [f"Domain: {domain}"]
    if hints:
        parts.append(f"Entities: {' / '.join(hints)}")
    if tips:
        parts.append(f"Query tips: {tips}")
    text = "; ".join(parts)
    if len(text) > 320:
        text = text[:319].rstrip("; ") + "…"
    return text
