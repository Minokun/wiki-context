"""Versioned immutable index builder: table-aware sub-chunking, dedup & FTS5.

Produces ``<mirrors>/.index/gen-<id>/bm25.sqlite`` + JSONL artifacts and
atomically swaps ``current.json`` so active readers experience zero-downtime
hot reloads.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import time
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from .config import VaultConfig
from .edges import extract_doc_links, extract_doc_targets
from .freshness import clean_source_ref, compute_wiki_freshness, parse_wiki_frontmatter, split_frontmatter
from .policy import POLICY_VERSION, mirror_skip_reason
from .search import (
    INDEX_SCHEMA_VERSION,
    build_fts_sqlite,
    classify_numeric_relation,
    extract_numeric_tokens,
    is_excluded_source,
    load_exclude_patterns,
    refresh_wiki_fts_sqlite,
    update_fts_sqlite_incremental,
)
from .state_lock import atomic_write_bytes, atomic_write_text, file_lock, replace_with_retry
from .time_utils import SHANGHAI_TZ, compact_slug_shanghai, iso_shanghai, to_shanghai_iso

SCHEMA_VERSION = INDEX_SCHEMA_VERSION
MAX_SECTION_LINES = 400
TARGET_CHUNK_LINES = 130
KEEP_GENERATIONS = 2
MAX_SIDECAR_BYTES = 16 * 1024 * 1024

_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_COPY_SUFFIX_RE = re.compile(r"(?:\s*[-_]?\s*(?:\(\d+\)|copy|副本))+$", re.I)
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_WCTX_SENTINEL_RE = re.compile(r"<!--\s*wctx-(?:page|asset):[^\n]*?-->")

_DOC_META_KEY_RE = re.compile(
    r"^\s*(?:[-*•]\s*)?(?:\*\*)?"
    r"([A-Za-z][A-Za-z0-9 _-]{1,24}|[\u4e00-\u9fff]{2,8})"
    r"(?:\*\*)?\s*[:：]\s*(?:\*\*)?(.+?)\s*$"
)
_DOC_META_H1_RE = re.compile(r"^\s{0,3}#\s+(.+?)\s*#*\s*$")
_DOC_META_EMPTY_VALS = frozenset({"-", "--", "---", "n/a", "na", "none", "null", "无", "暂无", "/"})
_DOC_META_WHITELIST: dict[str, str] = {
    "source": "Source",
    "publisher": "Source",
    "publication": "Source",
    "outlet": "Source",
    "来源": "Source",
    "出处": "Source",
    "发布单位": "Source",
    "起草单位": "Source",
    "published": "Published",
    "published_at": "Published",
    "published_date": "Published",
    "date": "Published",
    "pub_date": "Published",
    "发布日期": "Published",
    "发布时间": "Published",
    "日期": "Published",
    "时间": "Published",
    "签订时间": "Published",
    "出厂日期": "Published",
    "effective": "Effective",
    "effective_date": "Effective",
    "实施日期": "Effective",
    "生效日期": "Effective",
    "author": "Author",
    "authors": "Author",
    "by": "Author",
    "byline": "Author",
    "作者": "Author",
    "编制": "Author",
    "主编": "Author",
    "version": "Version",
    "ver": "Version",
    "revision": "Version",
    "版本": "Version",
    "版本号": "Version",
    "standard": "Standard",
    "standard_no": "Standard",
    "doc_no": "Standard",
    "document_id": "Standard",
    "标准号": "Standard",
    "标准编号": "Standard",
    "文件编号": "Standard",
    "报告编号": "Standard",
    "合同编号": "Standard",
    "编号": "Standard",
}
_DOC_META_ORDER = ("Source", "Published", "Effective", "Author", "Version", "Standard")


def _sanitize_meta_fragment(val: str, *, limit: int) -> str:
    txt = str(val or "").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    txt = txt.strip().strip('"').strip("'").strip("*").strip("`").strip()
    txt = txt.replace("</wiki_context>", "").replace("[S", "").replace(">", "")
    txt = re.sub(r"\s+", " ", txt).strip()
    if not txt or txt.lower() in _DOC_META_EMPTY_VALS:
        return ""
    if len(txt) > limit:
        txt = txt[: max(1, limit - 1)].rstrip() + "…"
    return txt


def extract_doc_meta(raw_text: str) -> dict | None:
    """Extract closed-whitelist document header metadata & 1-based line span after converter frontmatter."""
    if not raw_text:
        return None
    all_lines = raw_text.splitlines()
    fm_lines = 0
    is_converter_fm = False
    if raw_text.startswith("---\n") or raw_text.startswith("---\r\n"):
        for idx in range(1, min(len(all_lines), 32)):
            if all_lines[idx].strip() == "---":
                fm_lines = idx + 1
                fm_blob = "\n".join(all_lines[1:idx]).lower()
                if "source_hash:" in fm_blob and "converter:" in fm_blob:
                    is_converter_fm = True
                break

    title = ""
    fields: dict[str, str] = {}
    hit_lines: list[int] = []

    def _consume_kv_line(raw_ln: str, lineno_1b: int, *, allow_title_kv: bool = False) -> None:
        nonlocal title
        km = _DOC_META_KEY_RE.match(raw_ln)
        if not km:
            return
        raw_key = re.sub(r"\s+", "_", km.group(1).strip().lower())
        raw_key_spaced = re.sub(r"\s+", " ", km.group(1).strip().lower())
        if allow_title_kv and raw_key in {"title", "标题"} and not title:
            clean_t = _sanitize_meta_fragment(km.group(2), limit=60)
            if clean_t:
                title = clean_t
                hit_lines.append(lineno_1b)
            return
        canon = _DOC_META_WHITELIST.get(raw_key) or _DOC_META_WHITELIST.get(raw_key_spaced)
        if not canon or canon in fields:
            return
        clean_v = _sanitize_meta_fragment(km.group(2), limit=45)
        if clean_v:
            fields[canon] = clean_v
            hit_lines.append(lineno_1b)

    # If top YAML is author-provided (not converter wrapper), inspect it first
    if fm_lines > 0 and not is_converter_fm:
        for idx in range(1, fm_lines - 1):
            _consume_kv_line(all_lines[idx], idx + 1, allow_title_kv=True)

    # Skip blank lines after outer converter frontmatter
    cur = fm_lines
    while cur < len(all_lines) and not all_lines[cur].strip():
        cur += 1

    # Handle optional inner author YAML frontmatter right after converter wrapper
    scan_budget = 15
    scanned = 0
    if cur < len(all_lines) and all_lines[cur].strip() == "---":
        inner_end = None
        for j in range(cur + 1, min(len(all_lines), cur + 16)):
            if all_lines[j].strip() == "---":
                inner_end = j
                break
        if inner_end is not None:
            for j in range(cur + 1, inner_end):
                _consume_kv_line(all_lines[j], j + 1, allow_title_kv=True)
            scanned += (inner_end - cur + 1)
            cur = inner_end + 1

    while cur < len(all_lines) and scanned < scan_budget:
        ln = all_lines[cur]
        lineno = cur + 1
        scanned += 1
        cur += 1
        st = ln.strip()
        if not st:
            continue
        if not title:
            tm = _DOC_META_H1_RE.match(ln)
            if tm:
                clean_t = _sanitize_meta_fragment(tm.group(1), limit=60)
                if clean_t:
                    title = clean_t
                    hit_lines.append(lineno)
                continue
        _consume_kv_line(ln, lineno)

    if not title and not fields:
        return None

    parts: list[str] = []
    for k in _DOC_META_ORDER:
        val = fields.get(k)
        if val:
            parts.append(f"{k}={val}")
    fields_text = " | ".join(parts)
    if len(fields_text) > 120:
        # Keep whole key=val items within budget when possible
        packed: list[str] = []
        used = 0
        for item in parts:
            sep = 3 if packed else 0
            if used + sep + len(item) <= 120:
                packed.append(item)
                used += sep + len(item)
            elif not packed:
                packed.append(item[:119] + "…")
                break
        fields_text = " | ".join(packed)

    return {
        "meta_line_start": min(hit_lines) if hit_lines else (fm_lines + 1),
        "meta_line_end": max(hit_lines) if hit_lines else (fm_lines + 1),
        "title": title,
        "fields_text": fields_text,
    }


def _atomic_write_text(path: Path, text: str) -> None:
    atomic_write_text(path, text)


_STORAGE_SKIP_DIR_NAMES = frozenset({
    "node_modules",
    "__pycache__",
    ".git",
    ".venv",
    "venv",
    "dist",
    "build",
    "target",
    ".wiki-context",
})


def _dir_size_bytes(
    root: Path,
    *,
    skip_hidden_dirs: bool,
    skip_dir_names: frozenset[str],
    exclude_resolved: set[Path] | None = None,
) -> int:
    if not root.is_dir():
        return 0
    total = 0
    excl = exclude_resolved or set()
    try:
        for cur_dir, dirnames, filenames in os.walk(root, followlinks=False):
            kept: list[str] = []
            for dname in dirnames:
                if skip_hidden_dirs and dname.startswith("."):
                    continue
                if dname in skip_dir_names:
                    continue
                dpath = Path(cur_dir) / dname
                try:
                    if dpath.is_symlink():
                        continue
                    if dpath.resolve() in excl:
                        continue
                except OSError:
                    continue
                kept.append(dname)
            dirnames[:] = kept
            for fname in filenames:
                if skip_hidden_dirs and fname.startswith("."):
                    continue
                fpath = Path(cur_dir) / fname
                try:
                    st = os.lstat(fpath)
                    if stat.S_ISREG(st.st_mode):
                        total += st.st_size
                except OSError:
                    continue
    except OSError:
        return total
    return total


def compute_vault_storage_bytes(cfg: VaultConfig) -> dict[str, int]:
    """Compute total byte sizes of original sources and derived workspace artifacts."""
    derived_dirs: list[Path] = []
    seen_derived: set[Path] = set()
    for p in (cfg.mirrors_root, cfg.wiki_root, cfg.notes_root, cfg.index_root):
        try:
            rp = p.resolve()
        except OSError:
            continue
        if rp not in seen_derived:
            seen_derived.add(rp)
            derived_dirs.append(rp)

    source_bytes = 0
    seen_sources: set[Path] = set()
    for _mname, sroot in cfg.iter_source_roots():
        try:
            rs = sroot.resolve()
        except OSError:
            continue
        if rs in seen_sources or not rs.is_dir():
            continue
        seen_sources.add(rs)
        source_bytes += _dir_size_bytes(
            rs,
            skip_hidden_dirs=True,
            skip_dir_names=_STORAGE_SKIP_DIR_NAMES,
            exclude_resolved=seen_derived,
        )

    workspace_bytes = 0
    for rp in derived_dirs:
        if any(parent in seen_derived for parent in rp.parents):
            continue
        workspace_bytes += _dir_size_bytes(
            rp,
            skip_hidden_dirs=False,
            skip_dir_names=frozenset(),
        )

    return {"source_bytes": source_bytes, "workspace_bytes": workspace_bytes}


def _stream_write_jsonl(path: Path, rows: list[dict]) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{secrets.token_hex(4)}")
    h = hashlib.sha256()
    total_bytes = 0
    with tmp.open("wb") as fh:
        for r in rows:
            raw = (json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            fh.write(raw)
            h.update(raw)
            total_bytes += len(raw)
    replace_with_retry(tmp, path)
    return {"lines": len(rows), "bytes": total_bytes, "sha256": h.hexdigest()}


def _is_table_line(line: str) -> bool:
    s = line.strip()
    return s.startswith("|") and s.endswith("|") and len(s) >= 3


def _is_table_sep(line: str) -> bool:
    s = line.strip()
    if not (s.startswith("|") and s.endswith("|")):
        return False
    cells = [c.strip() for c in s.strip("|").split("|")]
    return bool(cells) and all(bool(re.match(r"^:?-{2,}:?$", c)) for c in cells)


def _extract_first_table_header(lines: list[str]) -> str:
    for i in range(len(lines) - 1):
        if _is_table_line(lines[i]) and _is_table_sep(lines[i + 1]):
            return f"{lines[i].strip()}\n{lines[i + 1].strip()}"
    return ""


def _trim_section_lines(lines: list[str], base_start: int) -> tuple[int, int, str]:
    """Strip leading/trailing blank lines while adjusting 1-based line offsets accurately."""
    s_idx = 0
    e_idx = len(lines)
    while s_idx < e_idx and not lines[s_idx].strip():
        s_idx += 1
    while e_idx > s_idx and not lines[e_idx - 1].strip():
        e_idx -= 1
    trimmed = lines[s_idx:e_idx]
    if not trimmed:
        return base_start, base_start, ""
    start_line = base_start + s_idx
    end_line = start_line + len(trimmed) - 1
    return start_line, end_line, "\n".join(trimmed).strip()


def split_markdown_sections(raw_text: str) -> list[dict]:
    """Split Markdown into table-aware sections (`<= MAX_SECTION_LINES` lines each).

    Line numbers (`line_start`, `line_end`) are 1-based over ``raw_text`` (including frontmatter)
    so ``wiki_read(start=line_start, end=line_end)`` aligns to the exact file lines.
    """
    all_lines = raw_text.splitlines()
    fm_lines = 0
    if raw_text.startswith("---\n") or raw_text.startswith("---\r\n"):
        for idx in range(1, len(all_lines)):
            if all_lines[idx].strip() == "---":
                fm_lines = idx + 1
                break

    raw_sections: list[tuple[str, int, int, list[str]]] = []
    heading_stack: list[tuple[int, str]] = []
    cur_heading = ""
    cur_start = fm_lines + 1
    cur_buf: list[str] = []

    for idx in range(fm_lines, len(all_lines)):
        lineno = idx + 1
        line = all_lines[idx]
        m = _HEADING_RE.match(line)
        if m:
            if any(x.strip() for x in cur_buf):
                raw_sections.append((cur_heading, cur_start, lineno - 1, cur_buf))
            lvl = len(m.group(1))
            htxt = m.group(2).strip()
            while heading_stack and heading_stack[-1][0] >= lvl:
                heading_stack.pop()
            heading_stack.append((lvl, htxt))
            cur_heading = " > ".join(h for _, h in heading_stack)
            cur_start = lineno
            cur_buf = [line]
        else:
            cur_buf.append(line)

    if any(x.strip() for x in cur_buf):
        raw_sections.append((cur_heading, cur_start, len(all_lines), cur_buf))

    chunks: list[dict] = []
    for hpath, s_line, e_line, lines in raw_sections:
        sec_table_hdr = _extract_first_table_header(lines)
        if len(lines) <= TARGET_CHUNK_LINES:
            t_start, t_end, t_text = _trim_section_lines(lines, s_line)
            if t_text:
                clean_h = _WCTX_SENTINEL_RE.sub("", hpath).strip()
                clean_t = _WCTX_SENTINEL_RE.sub("", t_text).strip()
                if clean_t:
                    chunks.append({
                        "heading_path": clean_h,
                        "table_header": sec_table_hdr,
                        "line_start": t_start,
                        "line_end": t_end,
                        "text": clean_t,
                    })
            continue

        # Sub-chunk long sections at blank lines or complete table row boundaries
        sub_start_offset = 0
        active_tbl_hdr = ""
        i = 0
        while i < len(lines):
            if i + 1 < len(lines) and _is_table_line(lines[i]) and _is_table_sep(lines[i + 1]):
                active_tbl_hdr = f"{lines[i].strip()}\n{lines[i + 1].strip()}"
            elif lines[i].strip() and not _is_table_line(lines[i]):
                if i > 0 and not lines[i - 1].strip():
                    active_tbl_hdr = ""

            span = i - sub_start_offset + 1
            should_cut = False
            if span >= MAX_SECTION_LINES:
                should_cut = True
            elif span >= TARGET_CHUNK_LINES:
                if not lines[i].strip():
                    should_cut = True
                elif _is_table_line(lines[i]) and not _is_table_sep(lines[i]):
                    should_cut = True

            if should_cut and i < len(lines) - 1:
                slice_lines = lines[sub_start_offset: i + 1]
                if any(x.strip() for x in slice_lines):
                    t_start, t_end, t_text = _trim_section_lines(slice_lines, s_line + sub_start_offset)
                    if t_text:
                        clean_h = _WCTX_SENTINEL_RE.sub("", hpath).strip()
                        clean_t = _WCTX_SENTINEL_RE.sub("", t_text).strip()
                        if clean_t:
                            hdr_for_chunk = _extract_first_table_header(slice_lines) or active_tbl_hdr or sec_table_hdr
                            chunks.append({
                                "heading_path": clean_h,
                                "table_header": hdr_for_chunk if any(_is_table_line(x) for x in slice_lines) else "",
                                "line_start": t_start,
                                "line_end": t_end,
                                "text": clean_t,
                            })
                sub_start_offset = i + 1
            i += 1

        if sub_start_offset < len(lines):
            tail = lines[sub_start_offset:]
            if any(x.strip() for x in tail):
                t_start, t_end, t_text = _trim_section_lines(tail, s_line + sub_start_offset)
                if t_text:
                    clean_h = _WCTX_SENTINEL_RE.sub("", hpath).strip()
                    clean_t = _WCTX_SENTINEL_RE.sub("", t_text).strip()
                    if clean_t:
                        hdr_for_tail = _extract_first_table_header(tail) or active_tbl_hdr or sec_table_hdr
                        chunks.append({
                            "heading_path": clean_h,
                            "table_header": hdr_for_tail if any(_is_table_line(x) for x in tail) else "",
                            "line_start": t_start,
                            "line_end": t_end,
                            "text": clean_t,
                        })

    return [c for c in chunks if c["text"]]


def _canonical_doc_priority(doc: dict) -> tuple[int, int, str]:
    src = doc.get("source") or ""
    stem = PurePosixPath(src).stem
    is_copy_named = 1 if _COPY_SUFFIX_RE.search(stem) else 0
    return (is_copy_named, len(src), src)


def assign_duplicates(
    docs: list[dict],
    *,
    num_tokens_by_src: dict[str, set[str]] | None = None,
) -> tuple[int, int]:
    """Fold exact (`source_hash`) and near-duplicate (`copy / (1)` stem + <=1% char delta, conflict-safe) docs."""
    by_hash: dict[str, list[dict]] = {}
    for d in docs:
        sh = d.get("source_hash")
        if isinstance(sh, str) and len(sh) >= 16:
            by_hash.setdefault(sh, []).append(d)

    dup_docs = 0
    dup_groups = 0
    for group in by_hash.values():
        if len(group) < 2:
            continue
        ordered = sorted(group, key=_canonical_doc_priority)
        primary = ordered[0]
        primary.setdefault("duplicates", [])
        dup_groups += 1
        for replica in ordered[1:]:
            replica["duplicate_of"] = primary["source"]
            primary["duplicates"].append(replica["source"])
            dup_docs += 1

    # Near-duplicate pass for same directory + copy-stripped stem + <=1% char count
    by_norm_stem: dict[tuple[str, str, str], list[dict]] = {}
    for d in docs:
        if d.get("duplicate_of"):
            continue
        p = PurePosixPath(d["source"])
        norm_stem = _COPY_SUFFIX_RE.sub("", p.stem).strip().lower()
        key = (str(p.parent), norm_stem, p.suffix.lower())
        by_norm_stem.setdefault(key, []).append(d)

    for group in by_norm_stem.values():
        if len(group) < 2:
            continue
        ordered = sorted(group, key=_canonical_doc_priority)
        primary = ordered[0]
        p_chars = int(primary.get("chars") or 0)
        if p_chars <= 0:
            continue
        p_nums = num_tokens_by_src.get(primary["source"]) if num_tokens_by_src is not None else None
        matched_replicas = []
        for cand in ordered[1:]:
            c_chars = int(cand.get("chars") or 0)
            if abs(c_chars - p_chars) / max(p_chars, 1) <= 0.01:
                if num_tokens_by_src is not None and p_nums is not None:
                    c_nums = num_tokens_by_src.get(cand["source"])
                    if c_nums is not None and classify_numeric_relation(p_nums, c_nums) == "conflict":
                        continue
                cand["duplicate_of"] = primary["source"]
                matched_replicas.append(cand["source"])
        if matched_replicas:
            primary.setdefault("duplicates", []).extend(matched_replicas)
            dup_docs += len(matched_replicas)
            dup_groups += 1

    return dup_docs, dup_groups


def _compute_primary_signature(cfg: VaultConfig) -> str:
    """Hash schema, config, manifests, and all Layer-2 mirrors (independent of Layer-3 `wiki/*.md`)."""
    h = hashlib.sha256()
    h.update(f"schema={SCHEMA_VERSION};policy={POLICY_VERSION};".encode("utf-8"))
    h.update(json.dumps(cfg.config_signature_dict(), sort_keys=True).encode("utf-8"))

    for meta_file in (
        cfg.mirrors_root / ".manifest.json",
        cfg.mirrors_root / ".failed.json",
        cfg.mirrors_root / ".skipped_media.json",
    ):
        if not meta_file.is_file():
            continue
        raw_bytes = meta_file.read_bytes()
        if meta_file.name == ".failed.json":
            try:
                loaded_f = json.loads(raw_bytes.decode("utf-8"))
                if isinstance(loaded_f, dict):
                    # Ignore volatile retry timestamps so permanently failing files do not trigger full index rebuilds.
                    norm_failed = {
                        k: (
                            {fk: fv for fk, fv in v.items() if fk != "at"}
                            if isinstance(v, dict)
                            else v
                        )
                        for k, v in loaded_f.items()
                    }
                    h.update(
                        json.dumps(norm_failed, sort_keys=True, ensure_ascii=False).encode("utf-8")
                    )
                    continue
            except (UnicodeDecodeError, ValueError):
                pass
        h.update(raw_bytes)

    if cfg.mirrors_root.is_dir():
        for mp in sorted(cfg.mirrors_root.rglob("*.md")):
            rel = mp.relative_to(cfg.mirrors_root).as_posix()
            if rel.startswith(".") or rel == "INDEX.md" or rel == "索引.md":
                continue
            try:
                st = mp.stat()
                h.update(f"M:{rel}:{st.st_size}:{st.st_mtime_ns}\n".encode("utf-8"))
            except OSError:
                pass

    return h.hexdigest()


def _compute_input_signature(cfg: VaultConfig, *, primary_sig: str | None = None) -> str:
    h = hashlib.sha256()
    p_sig = primary_sig if primary_sig is not None else _compute_primary_signature(cfg)
    h.update(f"primary={p_sig};".encode("utf-8"))

    if cfg.wiki_root.is_dir():
        wiki_root_res = cfg.wiki_root.resolve()
        for wp in sorted(cfg.wiki_root.rglob("*.md")):
            if wp.is_symlink():
                continue
            try:
                rel_w = wp.relative_to(cfg.wiki_root)
                if any(part.startswith(".") for part in rel_w.parts):
                    continue
                if wiki_root_res not in wp.resolve().parents:
                    continue
                st = wp.stat()
                h.update(f"W:{rel_w.as_posix()}:{st.st_size}:{st.st_mtime_ns}\n".encode("utf-8"))
            except (OSError, ValueError):
                pass

    return h.hexdigest()


def _collect_wiki_sections(cfg: VaultConfig, indexed_hashes: dict[str, str]) -> tuple[list[dict], int]:
    """Scan Layer-3 `wiki/*.md` pages and return `(wiki_sections, wiki_doc_count)`."""
    wiki_sections: list[dict] = []
    wiki_doc_count = 0
    if cfg.wiki_root.is_dir():
        wiki_root_res = cfg.wiki_root.resolve()
        for wp in sorted(cfg.wiki_root.rglob("*.md")):
            if wp.is_symlink():
                continue
            try:
                rel_w = wp.relative_to(cfg.wiki_root)
                if any(part.startswith(".") for part in rel_w.parts):
                    continue
                if wiki_root_res not in wp.resolve().parents:
                    continue
            except (OSError, ValueError):
                continue
            rel_posix = rel_w.as_posix()
            wiki_doc_count += 1
            raw_w = wp.read_text(encoding="utf-8", errors="replace")
            fm_w, _ = split_frontmatter(raw_w)
            w_meta = parse_wiki_frontmatter(fm_w)
            title = w_meta["title"] or wp.stem
            norm_refs = [
                cfg.normalize_source_ref(cleaned)
                for r in w_meta["sources"]
                if isinstance(r, str)
                for cleaned in (clean_source_ref(r),)
                if cfg.is_source_ref(cleaned)
            ]
            fresh_state = compute_wiki_freshness(
                norm_refs, w_meta["source_hashes"], indexed_hashes, cfg=cfg
            )
            cleaned_raw = _HTML_COMMENT_RE.sub("", raw_w)
            w_chunks = split_markdown_sections(cleaned_raw)
            for wc in w_chunks:
                wiki_sections.append({
                    "source": f"{cfg.wiki_prefix}{rel_posix}",
                    "title": title,
                    "heading": wc["heading_path"] or title,
                    "table_header": wc["table_header"],
                    "line_start": wc["line_start"],
                    "line_end": wc["line_end"],
                    "freshness": fresh_state,
                    "sources": norm_refs,
                    "text": wc["text"],
                })
    return wiki_sections, wiki_doc_count


def _compute_config_signature(cfg: VaultConfig, exclude_pats: tuple[str, ...]) -> str:
    h = hashlib.sha256()
    h.update(f"schema={SCHEMA_VERSION};policy={POLICY_VERSION};".encode("utf-8"))
    h.update(json.dumps(cfg.config_signature_dict(), sort_keys=True).encode("utf-8"))
    h.update(json.dumps(list(exclude_pats), ensure_ascii=False).encode("utf-8"))
    return h.hexdigest()


def _mirror_file_stat(cfg: VaultConfig, mirror_rel: str) -> tuple[int, int, int, int] | None:
    """Return `(md_size, md_mtime_ns, sidecar_size, sidecar_mtime_ns)` or None if missing."""
    m_path = cfg.mirrors_root / mirror_rel
    try:
        if m_path.is_symlink() or not m_path.is_file():
            return None
        st = m_path.stat()
    except OSError:
        return None
    orig_rel = mirror_rel[:-3] if mirror_rel.endswith(".md") else mirror_rel
    sc_path = cfg.mirrors_root / f"{orig_rel}.json"
    sc_size = -1
    sc_mtime = -1
    try:
        if sc_path.is_file() and not sc_path.is_symlink():
            sc_st = sc_path.stat()
            sc_size = int(sc_st.st_size)
            sc_mtime = int(sc_st.st_mtime_ns)
    except OSError:
        pass
    return (int(st.st_size), int(st.st_mtime_ns), sc_size, sc_mtime)


def _stream_filter_jsonl(
    src_path: Path,
    dst_path: Path,
    drop_sources: set[str],
    append_rows: list[dict],
) -> dict:
    """Byte-copy unchanged JSONL rows (skipping `drop_sources`), append `append_rows`, compute SHA-256."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst_path.with_name(f".{dst_path.name}.tmp-{os.getpid()}-{secrets.token_hex(4)}")
    h = hashlib.sha256()
    total_bytes = 0
    lines = 0
    # Fast byte-level precheck: only JSON-parse lines that contain one of the dropped source substrings
    drop_needles = [s.encode("utf-8") for s in drop_sources if s]
    drop_needles_esc = [json.dumps(s, ensure_ascii=True)[1:-1].encode("utf-8") for s in drop_sources if s]
    all_needles = tuple(dict.fromkeys([*drop_needles, *drop_needles_esc]))
    with src_path.open("rb") as rfh, tmp.open("wb") as wfh:
        for raw in rfh:
            if not raw.strip():
                continue
            if all_needles and any(n in raw for n in all_needles):
                try:
                    obj = json.loads(raw.decode("utf-8"))
                    if isinstance(obj, dict) and str(obj.get("source") or "") in drop_sources:
                        continue
                except (UnicodeDecodeError, ValueError):
                    pass
            wfh.write(raw)
            h.update(raw)
            total_bytes += len(raw)
            lines += 1
        for r in append_rows:
            raw = (json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            wfh.write(raw)
            h.update(raw)
            total_bytes += len(raw)
            lines += 1
    replace_with_retry(tmp, dst_path)
    return {"lines": lines, "bytes": total_bytes, "sha256": h.hexdigest()}


def _link_or_copy(src: Path, dst: Path) -> None:
    dst.unlink(missing_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _prune_old_generations(index_root: Path, gen_id: str) -> None:
    deferred = set(_sweep_trashed_generations(index_root, gen_id))
    gens = sorted(
        (p for p in index_root.iterdir() if p.is_dir() and p.name.startswith("gen-")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    kept = 0
    for g in gens:
        if g.name == gen_id or (g.name not in deferred and kept < KEEP_GENERATIONS):
            if g.name not in deferred:
                kept += 1
            continue
        try:
            shutil.rmtree(g)
            deferred.discard(g.name)
        except OSError:
            # Windows [WinError 32]: open bm25.sqlite read handle still draining; defer to .trash.json
            deferred.add(g.name)

    trash_file = index_root / ".trash.json"
    if deferred:
        _atomic_write_text(trash_file, json.dumps(sorted(deferred), indent=2) + "\n")
    elif trash_file.is_file():
        try:
            trash_file.unlink(missing_ok=True)
        except OSError:
            pass


MANAGED_MARKER = ".wctx-managed"


def _write_managed_marker(index_root: Path) -> None:
    """Mark `.index/` as owned by wiki-context.

    Vault-local legacy tooling (``scripts/wiki_index.py`` / ``oxr_sync.py``) checks this marker
    and delegates to ``wctx index`` instead of publishing an incompatible schema-3 generation.
    """
    marker = index_root / MANAGED_MARKER
    if marker.is_file():
        return
    try:
        _atomic_write_text(
            marker,
            json.dumps(
                {
                    "generator": "wiki-context",
                    "schema_version": SCHEMA_VERSION,
                    "note": "Index is owned by wiki-context; rebuild with `wctx index`, never with legacy scripts.",
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
    except OSError:
        pass


def _sweep_trashed_generations(index_root: Path, active_gen: str) -> list[str]:
    """Retry removing deferred `.trash.json` generations once old SQLite handles release."""
    trash_file = index_root / ".trash.json"
    if not trash_file.is_file():
        return []
    try:
        items = json.loads(trash_file.read_text(encoding="utf-8"))
        if not isinstance(items, list):
            items = []
    except (OSError, ValueError):
        items = []

    remaining: list[str] = []
    for name in items:
        if not isinstance(name, str) or not name or "/" in name or ".." in name:
            continue
        if name == active_gen:
            continue
        gpath = index_root / name
        if not gpath.exists():
            continue
        try:
            shutil.rmtree(gpath)
        except OSError:
            remaining.append(name)

    if remaining:
        _atomic_write_text(trash_file, json.dumps(sorted(set(remaining)), indent=2) + "\n")
    else:
        try:
            trash_file.unlink(missing_ok=True)
        except OSError:
            pass
    return remaining


def rebuild_index(
    vault: Path | str,
    *,
    force: bool = False,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict:
    """Build immutable `gen-<id>/bm25.sqlite` + JSONL snapshot and atomically swap `current.json`."""
    last_emit_phase = ""
    last_emit_ts = 0.0

    def _emit_idx(phase: str, done: int, total: int, current: str = "", *, force: bool = False) -> None:
        nonlocal last_emit_phase, last_emit_ts
        if on_progress is None:
            return
        now = time.monotonic()
        if not force and phase == last_emit_phase and (now - last_emit_ts) < 0.25:
            return
        last_emit_phase = phase
        last_emit_ts = now
        try:
            on_progress({"phase": phase, "done": done, "total": total, "current": current})
        except Exception:
            pass

    cfg = VaultConfig.load(vault)
    cfg.index_root.mkdir(parents=True, exist_ok=True)

    lock_path = cfg.index_root / ".build.lock"
    with file_lock(lock_path, blocking=True, busy_message="Another index build is running on this vault"):

        exclude_pats = load_exclude_patterns(cfg.root)
        config_sig = _compute_config_signature(cfg, exclude_pats)
        primary_sig = _compute_primary_signature(cfg)
        sig = _compute_input_signature(cfg, primary_sig=primary_sig)
        cur_path = cfg.index_root / "current.json"
        cur_meta: dict | None = None
        if not force and cur_path.is_file():
            try:
                loaded_cur = json.loads(cur_path.read_text(encoding="utf-8"))
                if isinstance(loaded_cur, dict):
                    cur_meta = loaded_cur
                gen_id = (cur_meta or {}).get("generation_id", "")
                if (
                    cur_meta is not None
                    and cur_meta.get("input_signature") == sig
                    and gen_id
                    and (cfg.index_root / gen_id / "bm25.sqlite").is_file()
                    and (cfg.index_root / "summary.json").is_file()
                ):
                    summary = json.loads((cfg.index_root / "summary.json").read_text(encoding="utf-8"))
                    return {**summary, "noop": True}
            except (OSError, ValueError):
                cur_meta = None

        # Fast incremental path: when only Layer-3 `wiki/*.md` changed and all Layer-2 mirrors are untouched,
        # reuse `docs/pages/sections.jsonl` and clone `bm25.sqlite` while rebuilding ONLY the 4 Wiki tables.
        if (
            not force
            and cur_meta is not None
            and cur_meta.get("schema_version") == SCHEMA_VERSION
            and cur_meta.get("primary_signature") == primary_sig
        ):
            prev_gen_id = str(cur_meta.get("generation_id") or "")
            prev_gen_dir = cfg.index_root / prev_gen_id if prev_gen_id else None
            prev_fstats = cur_meta.get("file_stats") if isinstance(cur_meta.get("file_stats"), dict) else {}
            if (
                prev_gen_dir is not None
                and (prev_gen_dir / "bm25.sqlite").is_file()
                and (prev_gen_dir / "summary.json").is_file()
                and all((prev_gen_dir / f).is_file() and f in prev_fstats for f in ("docs.jsonl", "pages.jsonl", "sections.jsonl"))
            ):
                try:
                    indexed_hashes: dict[str, str] = {}
                    with (prev_gen_dir / "docs.jsonl").open("r", encoding="utf-8") as dfh:
                        for raw_ln in dfh:
                            if not raw_ln.strip():
                                continue
                            d_row = json.loads(raw_ln)
                            if d_row.get("source") and d_row.get("source_hash"):
                                indexed_hashes[d_row["source"]] = d_row["source_hash"]
                    prev_summary = json.loads((prev_gen_dir / "summary.json").read_text(encoding="utf-8"))
                    _emit_idx("rebuilding_index", 0, 1, "正在刷新整理页索引...", force=True)
                    wiki_sections, wiki_doc_count = _collect_wiki_sections(cfg, indexed_hashes)
                    exclude_pats = load_exclude_patterns(cfg.root)
                    wiki_fts_rows = [
                        w for w in wiki_sections
                        if not is_excluded_source(w["source"], exclude_pats)
                        and not any(is_excluded_source(r, exclude_pats) for r in w["sources"])
                    ]

                    ts_str = compact_slug_shanghai()
                    gen_id = f"gen-{ts_str}-{sig[:8]}"
                    gen_dir = cfg.index_root / gen_id
                    while gen_dir.exists():
                        gen_id = f"gen-{ts_str}-{sig[:8]}-{secrets.token_hex(3)}"
                        gen_dir = cfg.index_root / gen_id
                    gen_dir.mkdir(parents=True, exist_ok=True)

                    for fname in ("docs.jsonl", "pages.jsonl", "sections.jsonl"):
                        _link_or_copy(prev_gen_dir / fname, gen_dir / fname)
                    wiki_stat = _stream_write_jsonl(gen_dir / "wiki_sections.jsonl", wiki_sections)

                    now_iso = iso_shanghai()
                    summary = {
                        **prev_summary,
                        "schema_version": SCHEMA_VERSION,
                        "generator": "wiki-context",
                        "generation_id": gen_id,
                        "generated_at": now_iso,
                        "wiki_docs": wiki_doc_count,
                        "wiki_sections": len(wiki_sections),
                    }
                    _atomic_write_text(gen_dir / "summary.json", json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
                    if (prev_gen_dir / "mirror_state.json").is_file():
                        _link_or_copy(prev_gen_dir / "mirror_state.json", gen_dir / "mirror_state.json")
                    refresh_wiki_fts_sqlite(prev_gen_dir / "bm25.sqlite", gen_dir / "bm25.sqlite", wiki_fts_rows)

                    for fname in ("wiki_sections.jsonl", "summary.json"):
                        dst = cfg.index_root / fname
                        tmp_dst = cfg.index_root / f".{fname}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
                        _link_or_copy(gen_dir / fname, tmp_dst)
                        replace_with_retry(tmp_dst, dst)
                    for fname in ("docs.jsonl", "pages.jsonl", "sections.jsonl", "mirror_state.json"):
                        if not (gen_dir / fname).is_file():
                            continue
                        dst = cfg.index_root / fname
                        if fname == "mirror_state.json":
                            continue
                        if not dst.is_file():
                            tmp_dst = cfg.index_root / f".{fname}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
                            _link_or_copy(gen_dir / fname, tmp_dst)
                            replace_with_retry(tmp_dst, dst)

                    current_payload = {
                        "schema_version": SCHEMA_VERSION,
                        "generator": "wiki-context",
                        "generation_id": gen_id,
                        "generated_at": now_iso,
                        "input_signature": sig,
                        "primary_signature": primary_sig,
                        "config_signature": config_sig,
                        "file_stats": {
                            "docs.jsonl": prev_fstats["docs.jsonl"],
                            "pages.jsonl": prev_fstats["pages.jsonl"],
                            "sections.jsonl": prev_fstats["sections.jsonl"],
                            "wiki_sections.jsonl": wiki_stat,
                        },
                    }
                    _atomic_write_text(cur_path, json.dumps(current_payload, ensure_ascii=False, indent=2) + "\n")
                    _write_managed_marker(cfg.index_root)
                    _prune_old_generations(cfg.index_root, gen_id)
                    _emit_idx("rebuilding_index", 1, 1, "整理页索引已刷新", force=True)
                    return {**summary, "wiki_only_refresh": True}
                except (OSError, ValueError, KeyError, sqlite3.Error):
                    # Clean up any partial fast-path generation dir and fall back cleanly to full rebuild
                    shutil.rmtree(gen_dir, ignore_errors=True)

        # Incremental Layer-2 fast path: when config/schema/policy match and only a small subset of
        # mirrors changed (add/modify/delete) without touching duplicate groups, clone `bm25.sqlite`,
        # apply exact per-source SQLite FTS5 + vocab DF deltas, and byte-filter JSONL artifacts.
        if (
            not force
            and cur_meta is not None
            and cur_meta.get("schema_version") == SCHEMA_VERSION
            and cur_meta.get("config_signature") == config_sig
        ):
            prev_gen_id = str(cur_meta.get("generation_id") or "")
            prev_gen_dir = cfg.index_root / prev_gen_id if prev_gen_id else None
            prev_state_path = (prev_gen_dir / "mirror_state.json") if prev_gen_dir is not None else None
            prev_fstats = cur_meta.get("file_stats") if isinstance(cur_meta.get("file_stats"), dict) else {}
            if (
                prev_gen_dir is not None
                and prev_state_path is not None
                and prev_state_path.is_file()
                and (prev_gen_dir / "bm25.sqlite").is_file()
                and (prev_gen_dir / "summary.json").is_file()
                and all((prev_gen_dir / f).is_file() and f in prev_fstats for f in ("docs.jsonl", "pages.jsonl", "sections.jsonl"))
            ):
                inc_gen_dir: Path | None = None
                try:
                    prev_state_raw = json.loads(prev_state_path.read_text(encoding="utf-8"))
                    prev_state: dict[str, dict] = prev_state_raw if isinstance(prev_state_raw, dict) else {}
                    manifest_inc: dict = {}
                    mp_inc = cfg.mirrors_root / ".manifest.json"
                    if mp_inc.is_file():
                        manifest_inc = json.loads(mp_inc.read_text(encoding="utf-8"))
                    cur_entries: dict[str, tuple[dict | None, bool, tuple[int, int, int, int]]] = {}
                    seen_inc: set[str] = set()
                    for src_rel, entry in sorted(manifest_inc.items()):
                        if not isinstance(entry, dict):
                            continue
                        m_rel = str(entry.get("mirror") or f"{src_rel}.md").lstrip("/")
                        seen_inc.add(m_rel)
                        st_t = _mirror_file_stat(cfg, m_rel)
                        if st_t is not None:
                            cur_entries[m_rel] = (entry, False, st_t)
                    if cfg.mirrors_root.is_dir():
                        for mp in sorted(cfg.mirrors_root.rglob("*.md")):
                            rel = mp.relative_to(cfg.mirrors_root).as_posix()
                            if rel in seen_inc or rel in {"INDEX.md", "索引.md"} or rel.startswith("."):
                                continue
                            st_t = _mirror_file_stat(cfg, rel)
                            if st_t is not None:
                                cur_entries[rel] = (None, True, st_t)

                    added_rels = [r for r in cur_entries if r not in prev_state]
                    removed_rels = [r for r in prev_state if r not in cur_entries]
                    modified_rels: list[str] = []
                    for r, (entry, is_orph, st_t) in cur_entries.items():
                        pst = prev_state.get(r)
                        if pst is None:
                            continue
                        cur_hash = str((entry.get("hash") if isinstance(entry, dict) else "") or pst.get("hash") or "")
                        if (
                            pst.get("size") != st_t[0]
                            or pst.get("mtime_ns") != st_t[1]
                            or pst.get("sidecar_size") != st_t[2]
                            or pst.get("sidecar_mtime_ns") != st_t[3]
                            or bool(pst.get("is_orphan")) != is_orph
                            or (entry is not None and cur_hash != str(pst.get("hash") or ""))
                        ):
                            modified_rels.append(r)

                    changed_rels = [*added_rels, *modified_rels, *removed_rels]
                    inc_limit = max(50, int(len(prev_state) * 0.10))
                    if 0 < len(changed_rels) <= inc_limit and len(prev_state) > 0:
                        # Abort to full rebuild if any removed/modified source participates in a dup group
                        touches_dup = any(bool(prev_state[r].get("has_dup_group")) for r in (*removed_rels, *modified_rels))
                        if not touches_dup:
                            # Load prev docs once to check duplicate collisions for new/modified docs and build indexed_hashes
                            prev_hashes_set: set[str] = set()
                            prev_stems_set: set[tuple[str, str, str]] = set()
                            prev_docs_by_src: dict[str, dict] = {}
                            drop_srcs: set[str] = {str(prev_state[r].get("source") or "") for r in (*removed_rels, *modified_rels) if prev_state[r].get("source")}
                            with (prev_gen_dir / "docs.jsonl").open("r", encoding="utf-8") as dfh:
                                for raw_ln in dfh:
                                    if not raw_ln.strip():
                                        continue
                                    drow = json.loads(raw_ln)
                                    ds = str(drow.get("source") or "")
                                    prev_docs_by_src[ds] = drow
                                    if ds in drop_srcs:
                                        continue
                                    sh_v = str(drow.get("source_hash") or "")
                                    if len(sh_v) >= 16:
                                        prev_hashes_set.add(sh_v)
                                    dp = PurePosixPath(ds)
                                    prev_stems_set.add((str(dp.parent), _COPY_SUFFIX_RE.sub("", dp.stem).strip().lower(), dp.suffix.lower()))

                            # Parse ONLY added/modified mirrors!
                            new_docs: list[dict] = []
                            new_pages: list[dict] = []
                            new_secs: list[dict] = []
                            new_l2_fts: list[dict] = []
                            new_doc_meta: list[dict] = []
                            new_doc_targets: list[tuple[str, str, str]] = []
                            new_doc_links: list[tuple[str, str, str]] = []
                            new_state = dict(prev_state)
                            for r in removed_rels:
                                new_state.pop(r, None)

                            new_hashes_seen: set[str] = set()
                            new_stems_seen: set[tuple[str, str, str]] = set()
                            dup_collision = False
                            inc_oversized_delta = 0
                            inc_policy_skipped_delta = 0
                            inc_orphan_delta = 0
                            for r in (*removed_rels, *modified_rels):
                                pst = prev_state[r]
                                if pst.get("policy_skipped"):
                                    inc_policy_skipped_delta -= 1
                                    if pst.get("oversized"):
                                        inc_oversized_delta -= 1
                                elif pst.get("is_orphan"):
                                    inc_orphan_delta -= 1

                            _emit_idx("rebuilding_index", 0, max(1, len(added_rels) + len(modified_rels)), "正在增量更新全文索引...", force=True)
                            for r in (*added_rels, *modified_rels):
                                entry, is_orph, st_t = cur_entries[r]
                                m_path = (cfg.mirrors_root / r).resolve()
                                if m_path.is_symlink() or cfg.mirrors_root.resolve() not in m_path.parents or not m_path.is_file():
                                    continue
                                skip = mirror_skip_reason(m_path, r, cfg=cfg, manifest_entry=entry)
                                orig_rel = r[:-3] if r.endswith(".md") else r
                                src_ref = f"{cfg.source_prefix}{orig_rel}"
                                if skip is not None:
                                    is_ov = skip.startswith("oversized")
                                    inc_policy_skipped_delta += 1
                                    if is_ov:
                                        inc_oversized_delta += 1
                                    new_state[r] = {
                                        "size": st_t[0], "mtime_ns": st_t[1],
                                        "sidecar_size": st_t[2], "sidecar_mtime_ns": st_t[3],
                                        "source": src_ref,
                                        "hash": str((entry.get("hash") if isinstance(entry, dict) else "") or ""),
                                        "is_orphan": is_orph, "policy_skipped": True, "oversized": is_ov, "has_dup_group": False,
                                    }
                                    continue

                                raw = m_path.read_text(encoding="utf-8", errors="replace")
                                fm, body = split_frontmatter(raw)
                                inner_fm, _ = split_frontmatter(body.lstrip())
                                fm_meta: dict[str, str] = {}
                                for block in (inner_fm, fm):
                                    for line in block.splitlines():
                                        if ":" in line:
                                            k, v = line.split(":", 1)
                                            val = v.strip().strip('"').strip("'")
                                            if val:
                                                fm_meta[k.strip()] = val
                                source_str = cfg.normalize_source_ref(fm_meta.get("source") or src_ref)
                                drop_srcs.add(source_str)
                                source_hash = (
                                    (entry.get("hash") if isinstance(entry, dict) else None)
                                    or fm_meta.get("source_hash")
                                    or ""
                                )
                                dp_new = PurePosixPath(source_str)
                                stem_key = (str(dp_new.parent), _COPY_SUFFIX_RE.sub("", dp_new.stem).strip().lower(), dp_new.suffix.lower())
                                if (len(source_hash) >= 16 and (source_hash in prev_hashes_set or source_hash in new_hashes_seen)) or stem_key in prev_stems_set or stem_key in new_stems_seen:
                                    dup_collision = True
                                    break
                                if len(source_hash) >= 16:
                                    new_hashes_seen.add(source_hash)
                                new_stems_seen.add(stem_key)

                                converter = (entry.get("converter") if isinstance(entry, dict) else None) or fm_meta.get("converter") or "unknown"
                                raw_conv_at = (entry.get("converted_at") if isinstance(entry, dict) else None) or fm_meta.get("converted_at") or ""
                                converted_at = to_shanghai_iso(str(raw_conv_at)) if raw_conv_at else ""
                                raw_src_mtime = (
                                    (entry.get("source_mtime") if isinstance(entry, dict) else None)
                                    or fm_meta.get("source_mtime") or fm_meta.get("svn_mtime")
                                    or fm_meta.get("modified_at") or fm_meta.get("updated_at") or ""
                                )
                                source_mtime = to_shanghai_iso(str(raw_src_mtime)) if raw_src_mtime else converted_at
                                if not source_mtime:
                                    try:
                                        source_mtime = iso_shanghai(dt.datetime.fromtimestamp(m_path.stat().st_mtime, tz=SHANGHAI_TZ))
                                    except OSError:
                                        source_mtime = ""
                                source_author = str(
                                    (entry.get("source_author") if isinstance(entry, dict) else None)
                                    or fm_meta.get("source_author") or fm_meta.get("svn_author")
                                    or fm_meta.get("author") or fm_meta.get("uploader") or ""
                                ).strip()

                                visual_pages: list[int] = []
                                warnings: list[str] = []
                                page_rows: list[dict] = []
                                sidecar_path = cfg.mirrors_root / f"{orig_rel}.json"
                                if sidecar_path.is_file() and not sidecar_path.is_symlink():
                                    try:
                                        if sidecar_path.stat().st_size <= MAX_SIDECAR_BYTES:
                                            sc = json.loads(sidecar_path.read_text(encoding="utf-8"))
                                            visual_pages = list(sc.get("visual_pages") or [])
                                            warnings = list(sc.get("warnings") or [])
                                            for p in sc.get("pages") or []:
                                                if not isinstance(p, dict):
                                                    continue
                                                b_texts = [
                                                    b.get("content", "")
                                                    for b in (p.get("blocks") or [])
                                                    if isinstance(b, dict) and b.get("format") != "placeholder"
                                                ]
                                                ptxt = "\n".join(x for x in b_texts if x).strip()
                                                page_rows.append({
                                                    "source": source_str,
                                                    "mirror": f"{cfg.mirror_prefix}{r}",
                                                    "page_num": p.get("page_num", 0),
                                                    "page_label": p.get("page_label") or f"Page {int(p.get('page_num', 0)) + 1}",
                                                    "text": ptxt,
                                                })
                                    except (OSError, ValueError):
                                        pass

                                sec_chunks = split_markdown_sections(raw)
                                sec_rows = [
                                    {
                                        "source": source_str,
                                        "mirror": f"{cfg.mirror_prefix}{r}",
                                        "heading_path": c["heading_path"],
                                        "table_header": c["table_header"],
                                        "line_start": c["line_start"],
                                        "line_end": c["line_end"],
                                        "text": c["text"],
                                    }
                                    for c in sec_chunks
                                ]

                                if not is_excluded_source(source_str, exclude_pats):
                                    if sec_rows:
                                        for s in sec_rows:
                                            new_l2_fts.append({
                                                "kind": "section",
                                                "source": s["source"],
                                                "heading": s["heading_path"],
                                                "table_header": s["table_header"],
                                                "line_start": s["line_start"],
                                                "line_end": s["line_end"],
                                                "mirror": s["mirror"],
                                                "text": s["text"],
                                            })
                                    else:
                                        for p in page_rows:
                                            if p["text"].strip():
                                                new_l2_fts.append({
                                                    "kind": "page",
                                                    "source": p["source"],
                                                    "heading": p["page_label"],
                                                    "page_num": p["page_num"],
                                                    "mirror": p["mirror"],
                                                    "text": p["text"],
                                                })
                                    d_meta = extract_doc_meta(raw)
                                    if d_meta is not None:
                                        new_doc_meta.append({"source": source_str, **d_meta})
                                    new_doc_targets.extend(extract_doc_targets(source_str, raw, cfg.source_prefix))
                                    new_doc_links.extend(extract_doc_links(source_str, raw, cfg.source_prefix))

                                if is_orph:
                                    inc_orphan_delta += 1
                                new_docs.append({
                                    "source": source_str,
                                    "mirror": f"{cfg.mirror_prefix}{r}",
                                    "source_hash": source_hash,
                                    "converter": converter,
                                    "converted_at": converted_at,
                                    "source_mtime": source_mtime,
                                    "source_author": source_author,
                                    "chars": len(body),
                                    "lines": len(raw.splitlines()),
                                    "pages": len(page_rows),
                                    "sections": len(sec_rows),
                                    "visual_pages": visual_pages,
                                    "warnings": warnings,
                                    "manifest": not is_orph,
                                })
                                new_pages.extend(page_rows)
                                new_secs.extend(sec_rows)
                                new_state[r] = {
                                    "size": st_t[0], "mtime_ns": st_t[1],
                                    "sidecar_size": st_t[2], "sidecar_mtime_ns": st_t[3],
                                    "source": source_str, "hash": source_hash,
                                    "is_orphan": is_orph, "policy_skipped": False, "oversized": False, "has_dup_group": False,
                                }

                            if not dup_collision:
                                indexed_hashes = {
                                    ds: str(dr.get("source_hash") or "")
                                    for ds, dr in prev_docs_by_src.items()
                                    if ds not in drop_srcs and dr.get("source_hash")
                                }
                                for nd in new_docs:
                                    if nd.get("source_hash"):
                                        indexed_hashes[nd["source"]] = nd["source_hash"]

                                wiki_sections, wiki_doc_count = _collect_wiki_sections(cfg, indexed_hashes)
                                wiki_fts_rows = [
                                    w for w in wiki_sections
                                    if not is_excluded_source(w["source"], exclude_pats)
                                    and not any(is_excluded_source(ref, exclude_pats) for ref in w["sources"])
                                ]

                                ts_str = compact_slug_shanghai()
                                gen_id = f"gen-{ts_str}-{sig[:8]}"
                                inc_gen_dir = cfg.index_root / gen_id
                                while inc_gen_dir.exists():
                                    gen_id = f"gen-{ts_str}-{sig[:8]}-{secrets.token_hex(3)}"
                                    inc_gen_dir = cfg.index_root / gen_id
                                inc_gen_dir.mkdir(parents=True, exist_ok=True)

                                fstats_inc = {
                                    "docs.jsonl": _stream_filter_jsonl(prev_gen_dir / "docs.jsonl", inc_gen_dir / "docs.jsonl", drop_srcs, new_docs),
                                    "pages.jsonl": _stream_filter_jsonl(prev_gen_dir / "pages.jsonl", inc_gen_dir / "pages.jsonl", drop_srcs, new_pages),
                                    "sections.jsonl": _stream_filter_jsonl(prev_gen_dir / "sections.jsonl", inc_gen_dir / "sections.jsonl", drop_srcs, new_secs),
                                    "wiki_sections.jsonl": _stream_write_jsonl(inc_gen_dir / "wiki_sections.jsonl", wiki_sections),
                                }

                                prev_summary = json.loads((prev_gen_dir / "summary.json").read_text(encoding="utf-8"))
                                by_conv_inc = dict(prev_summary.get("by_converter") or {})
                                for ds in drop_srcs:
                                    pd_old = prev_docs_by_src.get(ds)
                                    if pd_old:
                                        oc = str(pd_old.get("converter") or "unknown")
                                        by_conv_inc[oc] = max(0, int(by_conv_inc.get(oc, 0)) - 1)
                                        if by_conv_inc[oc] == 0:
                                            by_conv_inc.pop(oc, None)
                                for nd in new_docs:
                                    nc = str(nd.get("converter") or "unknown")
                                    by_conv_inc[nc] = int(by_conv_inc.get(nc, 0)) + 1

                                old_vis_dropped = sum(1 for ds in drop_srcs if (prev_docs_by_src.get(ds) or {}).get("visual_pages"))
                                new_vis_added = sum(1 for nd in new_docs if nd.get("visual_pages"))
                                now_iso = iso_shanghai()
                                failed_map_inc: dict = {}
                                fp_inc = cfg.mirrors_root / ".failed.json"
                                if fp_inc.is_file():
                                    try:
                                        failed_map_inc = json.loads(fp_inc.read_text(encoding="utf-8"))
                                    except ValueError:
                                        failed_map_inc = {}
                                summary_inc = {
                                    **prev_summary,
                                    "schema_version": SCHEMA_VERSION,
                                    "generator": "wiki-context",
                                    "generation_id": gen_id,
                                    "generated_at": now_iso,
                                    "docs": fstats_inc["docs.jsonl"]["lines"],
                                    "pages": fstats_inc["pages.jsonl"]["lines"],
                                    "sections": fstats_inc["sections.jsonl"]["lines"],
                                    "wiki_docs": wiki_doc_count,
                                    "wiki_sections": len(wiki_sections),
                                    "orphan_docs": max(0, int(prev_summary.get("orphan_docs") or 0) + inc_orphan_delta),
                                    "policy_skipped": max(0, int(prev_summary.get("policy_skipped") or 0) + inc_policy_skipped_delta),
                                    "oversized_skipped": max(0, int(prev_summary.get("oversized_skipped") or 0) + inc_oversized_delta),
                                    "docs_with_visual": max(0, int(prev_summary.get("docs_with_visual") or 0) - old_vis_dropped + new_vis_added),
                                    "failed_count": len(failed_map_inc),
                                    "failed_sources": sorted(failed_map_inc.keys())[:50],
                                    "by_converter": by_conv_inc,
                                }
                                _atomic_write_text(inc_gen_dir / "summary.json", json.dumps(summary_inc, ensure_ascii=False, indent=2) + "\n")
                                _atomic_write_text(inc_gen_dir / "mirror_state.json", json.dumps(new_state, ensure_ascii=False, separators=(",", ":")) + "\n")

                                update_fts_sqlite_incremental(
                                    prev_gen_dir / "bm25.sqlite",
                                    inc_gen_dir / "bm25.sqlite",
                                    removed_sources=drop_srcs,
                                    added_l2_rows=new_l2_fts,
                                    doc_meta_rows=new_doc_meta,
                                    doc_targets_rows=new_doc_targets,
                                    doc_links_rows=new_doc_links,
                                    wiki_rows=wiki_fts_rows,
                                )

                                for fname in ("docs.jsonl", "pages.jsonl", "sections.jsonl", "wiki_sections.jsonl", "summary.json"):
                                    dst = cfg.index_root / fname
                                    tmp_dst = cfg.index_root / f".{fname}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
                                    _link_or_copy(inc_gen_dir / fname, tmp_dst)
                                    replace_with_retry(tmp_dst, dst)

                                current_payload_inc = {
                                    "schema_version": SCHEMA_VERSION,
                                    "generator": "wiki-context",
                                    "generation_id": gen_id,
                                    "generated_at": now_iso,
                                    "input_signature": sig,
                                    "primary_signature": primary_sig,
                                    "config_signature": config_sig,
                                    "file_stats": fstats_inc,
                                }
                                _atomic_write_text(cur_path, json.dumps(current_payload_inc, ensure_ascii=False, indent=2) + "\n")
                                _write_managed_marker(cfg.index_root)
                                _prune_old_generations(cfg.index_root, gen_id)
                                _emit_idx("rebuilding_index", max(1, len(added_rels) + len(modified_rels)), max(1, len(added_rels) + len(modified_rels)), "增量索引更新完成", force=True)
                                return {
                                    **summary_inc,
                                    "primary_incremental": True,
                                    "incremental_added": len(added_rels),
                                    "incremental_modified": len(modified_rels),
                                    "incremental_removed": len(removed_rels),
                                }
                except (OSError, ValueError, KeyError, sqlite3.Error):
                    if inc_gen_dir is not None:
                        shutil.rmtree(inc_gen_dir, ignore_errors=True)

        manifest: dict = {}
        manifest_path = cfg.mirrors_root / ".manifest.json"
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        failed_map: dict = {}
        failed_path = cfg.mirrors_root / ".failed.json"
        if failed_path.is_file():
            try:
                failed_map = json.loads(failed_path.read_text(encoding="utf-8"))
            except ValueError:
                failed_map = {}

        docs: list[dict] = []
        pages_by_src: dict[str, list[dict]] = {}
        secs_by_src: dict[str, list[dict]] = {}
        doc_meta_by_src: dict[str, dict] = {}
        doc_targets_by_src: dict[str, list[tuple[str, str, str]]] = {}
        doc_links_by_src: dict[str, list[tuple[str, str, str]]] = {}
        num_tokens_by_src: dict[str, set[str]] = {}
        policy_skipped: list[str] = []
        oversized_skipped = 0
        orphan_docs = 0

        seen_mirrors: set[str] = set()
        mirror_state_entries: dict[str, dict] = {}
        mirror_rel_by_src: dict[str, str] = {}

        def ingest_one_mirror(mirror_rel: str, m_entry: dict | None, is_orphan: bool) -> None:
            nonlocal oversized_skipped, orphan_docs
            st_t = _mirror_file_stat(cfg, mirror_rel)
            m_path = (cfg.mirrors_root / mirror_rel).resolve()
            if st_t is None or m_path.is_symlink() or cfg.mirrors_root.resolve() not in m_path.parents or not m_path.is_file():
                return
            skip = mirror_skip_reason(m_path, mirror_rel, cfg=cfg, manifest_entry=m_entry)
            orig_rel = mirror_rel[:-3] if mirror_rel.endswith(".md") else mirror_rel
            src_ref = f"{cfg.source_prefix}{orig_rel}"
            if skip is not None:
                is_ov = skip.startswith("oversized")
                if is_ov:
                    oversized_skipped += 1
                policy_skipped.append(src_ref)
                mirror_state_entries[mirror_rel] = {
                    "size": st_t[0], "mtime_ns": st_t[1],
                    "sidecar_size": st_t[2], "sidecar_mtime_ns": st_t[3],
                    "source": src_ref,
                    "hash": str((m_entry.get("hash") if isinstance(m_entry, dict) else "") or ""),
                    "is_orphan": is_orphan, "policy_skipped": True, "oversized": is_ov, "has_dup_group": False,
                }
                return

            raw = m_path.read_text(encoding="utf-8", errors="replace")
            fm, body = split_frontmatter(raw)
            inner_fm, _ = split_frontmatter(body.lstrip())
            fm_meta: dict[str, str] = {}
            for block in (inner_fm, fm):
                for line in block.splitlines():
                    if ":" in line:
                        k, v = line.split(":", 1)
                        val = v.strip().strip('"').strip("'")
                        if val:
                            fm_meta[k.strip()] = val

            source_str = cfg.normalize_source_ref(fm_meta.get("source") or src_ref)
            num_tokens_by_src[source_str] = extract_numeric_tokens(body[:12000])
            source_hash = (
                (m_entry.get("hash") if isinstance(m_entry, dict) else None)
                or fm_meta.get("source_hash")
                or ""
            )
            converter = (
                (m_entry.get("converter") if isinstance(m_entry, dict) else None)
                or fm_meta.get("converter")
                or "unknown"
            )
            raw_conv_at = (
                (m_entry.get("converted_at") if isinstance(m_entry, dict) else None)
                or fm_meta.get("converted_at")
                or ""
            )
            converted_at = to_shanghai_iso(str(raw_conv_at)) if raw_conv_at else ""
            raw_src_mtime = (
                (m_entry.get("source_mtime") if isinstance(m_entry, dict) else None)
                or fm_meta.get("source_mtime")
                or fm_meta.get("svn_mtime")
                or fm_meta.get("modified_at")
                or fm_meta.get("updated_at")
                or ""
            )
            source_mtime = to_shanghai_iso(str(raw_src_mtime)) if raw_src_mtime else converted_at
            if not source_mtime:
                try:
                    source_mtime = iso_shanghai(
                        dt.datetime.fromtimestamp(m_path.stat().st_mtime, tz=SHANGHAI_TZ)
                    )
                except OSError:
                    source_mtime = ""
            source_author = str(
                (m_entry.get("source_author") if isinstance(m_entry, dict) else None)
                or fm_meta.get("source_author")
                or fm_meta.get("svn_author")
                or fm_meta.get("author")
                or fm_meta.get("uploader")
                or ""
            ).strip()

            visual_pages: list[int] = []
            warnings: list[str] = []
            page_rows: list[dict] = []
            sidecar_path = cfg.mirrors_root / f"{orig_rel}.json"
            if sidecar_path.is_file() and not sidecar_path.is_symlink():
                try:
                    if sidecar_path.stat().st_size <= MAX_SIDECAR_BYTES:
                        sc = json.loads(sidecar_path.read_text(encoding="utf-8"))
                        visual_pages = list(sc.get("visual_pages") or [])
                        warnings = list(sc.get("warnings") or [])
                        for p in sc.get("pages") or []:
                            if not isinstance(p, dict):
                                continue
                            b_texts = [
                                b.get("content", "")
                                for b in (p.get("blocks") or [])
                                if isinstance(b, dict) and b.get("format") != "placeholder"
                            ]
                            ptxt = "\n".join(x for x in b_texts if x).strip()
                            page_rows.append({
                                "source": source_str,
                                "mirror": f"{cfg.mirror_prefix}{mirror_rel}",
                                "page_num": p.get("page_num", 0),
                                "page_label": p.get("page_label") or f"Page {int(p.get('page_num', 0)) + 1}",
                                "text": ptxt,
                            })
                except (OSError, ValueError):
                    pass

            sec_chunks = split_markdown_sections(raw)
            sec_rows = [
                {
                    "source": source_str,
                    "mirror": f"{cfg.mirror_prefix}{mirror_rel}",
                    "heading_path": c["heading_path"],
                    "table_header": c["table_header"],
                    "line_start": c["line_start"],
                    "line_end": c["line_end"],
                    "text": c["text"],
                }
                for c in sec_chunks
            ]

            d_meta = extract_doc_meta(raw)
            if d_meta is not None:
                doc_meta_by_src[source_str] = {"source": source_str, **d_meta}
            doc_targets_by_src[source_str] = extract_doc_targets(source_str, raw, cfg.source_prefix)
            doc_links_by_src[source_str] = extract_doc_links(source_str, raw, cfg.source_prefix)

            if is_orphan:
                orphan_docs += 1

            docs.append({
                "source": source_str,
                "mirror": f"{cfg.mirror_prefix}{mirror_rel}",
                "source_hash": source_hash,
                "converter": converter,
                "converted_at": converted_at,
                "source_mtime": source_mtime,
                "source_author": source_author,
                "chars": len(body),
                "lines": len(raw.splitlines()),
                "pages": len(page_rows),
                "sections": len(sec_rows),
                "visual_pages": visual_pages,
                "warnings": warnings,
                "manifest": not is_orphan,
            })
            pages_by_src[source_str] = page_rows
            secs_by_src[source_str] = sec_rows
            mirror_rel_by_src[source_str] = mirror_rel
            mirror_state_entries[mirror_rel] = {
                "size": st_t[0], "mtime_ns": st_t[1],
                "sidecar_size": st_t[2], "sidecar_mtime_ns": st_t[3],
                "source": source_str, "hash": source_hash,
                "is_orphan": is_orphan, "policy_skipped": False, "oversized": False, "has_dup_group": False,
            }

        manifest_items = [
            (src_rel, entry)
            for src_rel, entry in sorted(manifest.items())
            if isinstance(entry, dict)
        ]
        total_mirrors = len(manifest_items)
        _emit_idx("rebuilding_index", 0, total_mirrors, "正在读取文档镜像...", force=True)
        for idx, (src_rel, entry) in enumerate(manifest_items, start=1):
            src_norm = src_rel.replace("\\", "/")
            label = f"{src_norm.split('/', 1)[0]} / {Path(src_norm).name}" if "/" in src_norm else Path(src_norm).name
            _emit_idx(
                "rebuilding_index",
                idx,
                total_mirrors,
                label,
                force=(idx == 1 or idx == total_mirrors or idx % 100 == 0),
            )
            m_rel = str(entry.get("mirror") or f"{src_rel}.md").lstrip("/")
            seen_mirrors.add(m_rel)
            ingest_one_mirror(m_rel, entry, is_orphan=False)

        if cfg.mirrors_root.is_dir():
            for mp in sorted(cfg.mirrors_root.rglob("*.md")):
                rel = mp.relative_to(cfg.mirrors_root).as_posix()
                if rel in seen_mirrors or rel in {"INDEX.md", "索引.md"}:
                    continue
                ingest_one_mirror(rel, None, is_orphan=True)

        dup_docs, dup_groups = assign_duplicates(docs, num_tokens_by_src=num_tokens_by_src)
        duplicate_sources = {d["source"] for d in docs if d.get("duplicate_of")}
        for d in docs:
            if d.get("duplicate_of") or d.get("duplicates"):
                mrel_d = mirror_rel_by_src.get(d["source"])
                if mrel_d and mrel_d in mirror_state_entries:
                    mirror_state_entries[mrel_d]["has_dup_group"] = True

        all_pages = [p for src, plist in pages_by_src.items() if src not in duplicate_sources for p in plist]
        all_sections = [s for src, slist in secs_by_src.items() if src not in duplicate_sources for s in slist]

        indexed_hashes = {
            d["source"]: d["source_hash"]
            for d in docs
            if d.get("source_hash")
        }

        # Pre-index Layer-3 `wiki/*.md`
        wiki_sections, wiki_doc_count = _collect_wiki_sections(cfg, indexed_hashes)

        exclude_pats = load_exclude_patterns(cfg.root)
        l2_fts_rows: list[dict] = []
        srcs_with_sec: set[str] = set()
        for s in all_sections:
            if is_excluded_source(s["source"], exclude_pats):
                continue
            srcs_with_sec.add(s["source"])
            l2_fts_rows.append({
                "kind": "section",
                "source": s["source"],
                "heading": s["heading_path"],
                "table_header": s["table_header"],
                "line_start": s["line_start"],
                "line_end": s["line_end"],
                "mirror": s["mirror"],
                "text": s["text"],
            })
        for p in all_pages:
            if is_excluded_source(p["source"], exclude_pats) or p["source"] in srcs_with_sec or not p["text"].strip():
                continue
            l2_fts_rows.append({
                "kind": "page",
                "source": p["source"],
                "heading": p["page_label"],
                "page_num": p["page_num"],
                "mirror": p["mirror"],
                "text": p["text"],
            })

        wiki_fts_rows = [
            w for w in wiki_sections
            if not is_excluded_source(w["source"], exclude_pats)
            and not any(is_excluded_source(r, exclude_pats) for r in w["sources"])
        ]

        ts_str = compact_slug_shanghai()
        gen_id = f"gen-{ts_str}-{sig[:8]}"
        gen_dir = cfg.index_root / gen_id
        while gen_dir.exists():
            gen_id = f"gen-{ts_str}-{sig[:8]}-{secrets.token_hex(3)}"
            gen_dir = cfg.index_root / gen_id
        gen_dir.mkdir(parents=True, exist_ok=True)

        by_conv: dict[str, int] = {}
        for d in docs:
            by_conv[d["converter"]] = by_conv.get(d["converter"], 0) + 1

        skipped_media: dict = {}
        skipped_media_path = cfg.mirrors_root / ".skipped_media.json"
        if skipped_media_path.is_file():
            try:
                loaded_sm = json.loads(skipped_media_path.read_text(encoding="utf-8"))
                if isinstance(loaded_sm, dict):
                    skipped_media = loaded_sm
            except (OSError, ValueError):
                skipped_media = {}

        storage_bytes = compute_vault_storage_bytes(cfg)

        summary = {
            "schema_version": SCHEMA_VERSION,
            "generator": "wiki-context",
            "generation_id": gen_id,
            "generated_at": iso_shanghai(),
            "vault": cfg.name,
            "layout": cfg.layout,
            "docs": len(docs),
            "source_bytes": storage_bytes["source_bytes"],
            "workspace_bytes": storage_bytes["workspace_bytes"],
            "orphan_docs": orphan_docs,
            "duplicate_docs": dup_docs,
            "duplicate_groups": dup_groups,
            "pages": len(all_pages),
            "sections": len(all_sections),
            "wiki_docs": wiki_doc_count,
            "wiki_sections": len(wiki_sections),
            "policy_skipped": len(policy_skipped),
            "policy_skipped_sources": policy_skipped[:200],
            "skipped_image_count": int(skipped_media.get("skipped_image_count") or 0),
            "skipped_image_dirs": dict(list((skipped_media.get("skipped_image_dirs") or {}).items())[:80]),
            "oversized_skipped": oversized_skipped,
            "docs_with_visual": sum(1 for d in docs if d.get("visual_pages")),
            "failed_count": len(failed_map),
            "failed_sources": sorted(failed_map.keys())[:50],
            "by_converter": by_conv,
        }

        fstats = {
            "docs.jsonl": _stream_write_jsonl(gen_dir / "docs.jsonl", docs),
            "pages.jsonl": _stream_write_jsonl(gen_dir / "pages.jsonl", all_pages),
            "sections.jsonl": _stream_write_jsonl(gen_dir / "sections.jsonl", all_sections),
            "wiki_sections.jsonl": _stream_write_jsonl(gen_dir / "wiki_sections.jsonl", wiki_sections),
        }
        _atomic_write_text(gen_dir / "summary.json", json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        _atomic_write_text(gen_dir / "mirror_state.json", json.dumps(mirror_state_entries, ensure_ascii=False, separators=(",", ":")) + "\n")
        doc_meta_rows = [
            row
            for src, row in doc_meta_by_src.items()
            if src not in duplicate_sources and not is_excluded_source(src, exclude_pats)
        ]
        doc_targets_rows = [
            row
            for src in sorted(doc_targets_by_src)
            if src not in duplicate_sources and not is_excluded_source(src, exclude_pats)
            for row in doc_targets_by_src[src]
        ]
        doc_links_rows = [
            row
            for src in sorted(doc_links_by_src)
            if src not in duplicate_sources and not is_excluded_source(src, exclude_pats)
            for row in doc_links_by_src[src]
        ]
        _emit_idx("rebuilding_index", total_mirrors, max(1, total_mirrors), "正在写入全文检索库...", force=True)
        build_fts_sqlite(
            gen_dir / "bm25.sqlite",
            l2_fts_rows,
            wiki_fts_rows,
            doc_meta_rows=doc_meta_rows,
            doc_targets_rows=doc_targets_rows,
            doc_links_rows=doc_links_rows,
        )

        # Dual-publish root JSONL via hardlinks (zero extra disk on POSIX) for tooling compatibility, then atomically swap current.json
        for fname in ("docs.jsonl", "pages.jsonl", "sections.jsonl", "wiki_sections.jsonl", "summary.json"):
            dst = cfg.index_root / fname
            tmp_dst = cfg.index_root / f".{fname}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
            _link_or_copy(gen_dir / fname, tmp_dst)
            replace_with_retry(tmp_dst, dst)

        current_payload = {
            "schema_version": SCHEMA_VERSION,
            "generator": "wiki-context",
            "generation_id": gen_id,
            "generated_at": summary["generated_at"],
            "input_signature": sig,
            "primary_signature": primary_sig,
            "config_signature": config_sig,
            "file_stats": fstats,
        }
        _atomic_write_text(cur_path, json.dumps(current_payload, ensure_ascii=False, indent=2) + "\n")
        _write_managed_marker(cfg.index_root)
        _prune_old_generations(cfg.index_root, gen_id)

        return summary


def check_index(vault: Path | str, *, deep: bool = False) -> tuple[bool, list[str]]:
    """Verify index freshness, framing, and optional SHA-256 integrity."""
    cfg = VaultConfig.load(vault)
    msgs: list[str] = []
    cur_path = cfg.index_root / "current.json"
    sum_path = cfg.index_root / "summary.json"
    if not cur_path.is_file() or not sum_path.is_file():
        return False, ["ERROR: Index missing current.json or summary.json"]

    try:
        cur = json.loads(cur_path.read_text(encoding="utf-8"))
        summary = json.loads(sum_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return False, [f"ERROR: Corrupt index metadata JSON: {exc}"]

    ok = True
    expected_sig = _compute_input_signature(cfg)
    if cur.get("input_signature") != expected_sig:
        ok = False
        msgs.append("ERROR: Index signature is stale relative to current mirrors/wiki")

    gen_id = cur.get("generation_id", "")
    db_file = cfg.index_root / gen_id / "bm25.sqlite"
    if not gen_id or not db_file.is_file():
        ok = False
        msgs.append(f"ERROR: Missing FTS5 database {gen_id}/bm25.sqlite")

    fstats = cur.get("file_stats") or {}
    for fname in ("docs.jsonl", "pages.jsonl", "sections.jsonl", "wiki_sections.jsonl"):
        fpath = cfg.index_root / fname
        if not fpath.is_file():
            ok = False
            msgs.append(f"ERROR: Missing {fname}")
            continue
        if deep:
            h = hashlib.sha256()
            lines = 0
            with fpath.open("rb") as fh:
                for raw_line in fh:
                    h.update(raw_line)
                    if raw_line.strip():
                        json.loads(raw_line.decode("utf-8"))
                        lines += 1
            st_meta = fstats.get(fname) or {}
            if st_meta.get("lines") != lines or st_meta.get("sha256") != h.hexdigest():
                ok = False
                msgs.append(f"ERROR: Deep checksum/line mismatch on {fname}")

    msgs.append(
        f"INFO: generation={gen_id} docs={summary.get('docs', 0)} "
        f"sections={summary.get('sections', 0)} wiki_docs={summary.get('wiki_docs', 0)}"
    )
    return ok, msgs
