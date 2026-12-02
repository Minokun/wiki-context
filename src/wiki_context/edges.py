"""Zero-dependency P1 standard-code normalization & derived structural edge extraction.

Extracts deterministic, inspectable structural targets and outgoing references from
already-converted Markdown mirrors without any LLM calls or external dependencies:
  - ``[[wikilink]]`` and ``[[wikilink|alias]]`` stems
  - Relative Markdown links ``[label](rel.md)`` (excluding image embeds & URLs)
  - Canonicalized engineering standard identifiers (``TB/T 2075.1-2020``,
    ``GB/T 32575-2023``, ``IEC 60870-5-104``, ``ISO 8601``, ``RFC 9110``, ``EN 50119``)
"""

from __future__ import annotations

import os
import re
from pathlib import PurePosixPath

_CN_SLASH_PREFIXES = r"(?:GB/T|GBT|TB/T|TBT|DL/T|DLT|JT/T|JTT|NB/T|NBT|JB/T|JBT|QB/T|QBT)"
STD_CODE_RE = re.compile(
    rf"(?<![A-Za-z0-9])("
    rf"(?i:{_CN_SLASH_PREFIXES}|IEC|ISO|RFC|IEEE)"
    rf"|GB|TB|EN"
    rf")\s*[-–—]?\s*"
    r"(\d+(?:[.\-]\d+)*(?:\s*[-–—]\s*\d{4})?)(?![A-Za-z0-9])",
)

_WIKILINK_RE = re.compile(r"\[\[([^\]|\n#]+)(?:#[^\]|\n]*)?(?:\|[^\]]*)?\]\]")
_MDLINK_RE = re.compile(r"(?<!!)\[[^\]]+\]\(([^)\s#]+?\.(?:md|txt|pdf|docx|rst))(?:#[^)]*)?\)", re.IGNORECASE)
_STD_DECL_RE = re.compile(r"(?:标准编号|Standard\s+ID)\s*[:：]\s*([^\n（(]+)", re.IGNORECASE)
_FRONTMATTER_RE = re.compile(r"^---\s*\n.*?\n---\s*(?:\n|$)", re.DOTALL)

_GENERIC_STEMS = frozenset({"index", "readme", "overview", "summary", "目录", "索引", "总览", "简介"})
_SLASH_T_ALIASES = frozenset({"GBT", "TBT", "DLT", "JTT", "NBT", "JBT", "QBT"})


def p1_edges_enabled() -> bool:
    return os.environ.get("WCTX_ENABLE_P1_STRUCTURAL_EDGES", "1").strip().lower() not in {"0", "false", "no"}


def normalize_std_code(prefix: str, body: str) -> str:
    """Canonicalize standard identifier while preserving hyphenated international/year codes."""
    pfx = prefix.upper().replace(" ", "")
    if pfx in _SLASH_T_ALIASES:
        pfx = pfx[:-1] + "/T"
    norm_body = re.sub(r"\s*[-–—]\s*", "-", body.strip())
    return f"{pfx} {norm_body}"


def extract_canonical_std_variants(text: str) -> list[tuple[str, str]]:
    """Return deterministic ``(raw_match, canonical_code)`` pairs found in ``text``."""
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for m in STD_CODE_RE.finditer(text or ""):
        raw = m.group(0).strip()
        can = normalize_std_code(m.group(1), m.group(2))
        key = (raw, can)
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _strip_source_rel(source_ref: str, source_prefix: str) -> str:
    if source_prefix and source_ref.startswith(source_prefix):
        return source_ref[len(source_prefix):]
    if "/" in source_ref:
        first, rest = source_ref.split("/", 1)
        if first in {"sources", "史料"}:
            return rest
    return source_ref


def _strip_frontmatter(raw_text: str) -> str:
    if not raw_text:
        return ""
    m = _FRONTMATTER_RE.match(raw_text)
    return raw_text[m.end():] if m else raw_text


def _extract_declared_std_ids(body: str) -> list[str]:
    """Extract canonical standard IDs formally declared as this document's own standard number."""
    head_chunk = body[:600]
    declared: list[str] = []
    seen: set[str] = set()
    for m_decl in _STD_DECL_RE.finditer(head_chunk):
        m_std = STD_CODE_RE.search(m_decl.group(1))
        if m_std:
            can = normalize_std_code(m_std.group(1), m_std.group(2)).lower()
            if can not in seen:
                seen.add(can)
                declared.append(can)
    if not declared:
        for ln in head_chunk.splitlines():
            st = ln.strip()
            if not st:
                continue
            if st.startswith("#"):
                m_std = STD_CODE_RE.search(st)
                if m_std:
                    can = normalize_std_code(m_std.group(1), m_std.group(2)).lower()
                    if can not in seen:
                        seen.add(can)
                        declared.append(can)
            break
    return declared


def extract_doc_targets(
    source_ref: str,
    raw_text: str,
    source_prefix: str = "",
) -> list[tuple[str, str, str]]:
    """Return deduplicated ``(target_key, target_kind, target_source)`` rows for a document."""
    if not source_ref:
        return []
    rel = _strip_source_rel(source_ref, source_prefix)
    body = _strip_frontmatter(raw_text)
    out: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(t_key: str, t_kind: str) -> None:
        clean = t_key.strip().lower()
        if not clean or (clean, t_kind) in seen:
            return
        seen.add((clean, t_kind))
        out.append((clean, t_kind, source_ref))

    stem = PurePosixPath(rel).stem.lower()
    if stem and len(stem) >= 2 and stem not in _GENERIC_STEMS:
        _add(stem, "wikilink_stem")

    if rel:
        _add(rel, "path")

    for std_id in _extract_declared_std_ids(body):
        _add(std_id, "std_id")

    return out


def extract_doc_links(
    source_ref: str,
    raw_text: str,
    source_prefix: str = "",
) -> list[tuple[str, str, str]]:
    """Return deduplicated, sorted ``(src_source, target_key, edge_type)`` outgoing edges."""
    if not source_ref or not raw_text:
        return []
    rel = _strip_source_rel(source_ref, source_prefix)
    rel_dir = PurePosixPath(rel).parent
    body = _strip_frontmatter(raw_text)
    own_std_ids = set(_extract_declared_std_ids(body))

    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, str, str]] = []

    def _add_link(t_key: str, etype: str) -> None:
        clean = t_key.strip().lower()
        if not clean or (clean, etype) in seen:
            return
        seen.add((clean, etype))
        out.append((source_ref, clean, etype))

    for m in _WIKILINK_RE.finditer(body):
        raw_target = m.group(1).strip()
        if not raw_target or "://" in raw_target:
            continue
        norm_target = PurePosixPath(raw_target).name if "/" not in raw_target else raw_target.lstrip("/")
        _add_link(norm_target, "wikilink")

    for m in _MDLINK_RE.finditer(body):
        raw_href = m.group(1).strip()
        if not raw_href or "://" in raw_href or raw_href.lower().startswith("mailto:"):
            continue
        if raw_href.startswith("/"):
            continue
        parts: list[str] = [p for p in rel_dir.parts if p not in {"", "."}]
        escaped = False
        for seg in PurePosixPath(raw_href).parts:
            if seg == "..":
                if not parts:
                    escaped = True
                    break
                parts.pop()
            elif seg not in {"", "."}:
                parts.append(seg)
        if escaped or not parts:
            continue
        _add_link("/".join(parts), "md_link")

    for m in STD_CODE_RE.finditer(body):
        can = normalize_std_code(m.group(1), m.group(2)).lower()
        if can not in own_std_ids:
            _add_link(can, "std_citation")

    out.sort(key=lambda item: (item[2], item[1]))
    return out
