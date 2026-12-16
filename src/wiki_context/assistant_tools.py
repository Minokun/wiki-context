"""Cross-vault EvidencePool, Markdown fallback parser, and declarative two-tool executor (Step B2).

Pure Python standard library only. Enforces hard read-only whitelist,
cross-sensitive-pool isolation, 0-based page numbering, hard read truncation,
and legacy gateway Markdown fallback parsing.
"""

from __future__ import annotations

import math
import re
import threading
import time
from collections.abc import Callable
from typing import Any

from .assistant import (
    AGENT_ALLOWED_TOOLS,
    AssistantCancelled,
    CancelToken,
    estimate_tokens,
    format_evidence_entry,
    memory_hit_source,
    order_wiki_and_primary_hits,
)
from .telemetry import apply_secret_scrub

KB_CONTEXT_AGENT_MAX_TOKENS = 1000
KB_READ_LINES_MAX_CHARS = 3000
KB_READ_OUTLINE_MAX_SECTIONS = 60
KB_READ_OUTLINE_MAX_CHARS = 3000
KB_SEARCH_DEFAULT_K = 10
KB_SEARCH_MAX_K = 20
LINE_MERGE_GAP = 3

_HDR_WIKI_RE = re.compile(r"^###\s+\[W\d+\]\s+(.+)$")
_HDR_PRIM_RE = re.compile(r"^###\s+\[S\d+\]\s+(.+)$")
_READ_MORE_TAIL_RE = re.compile(r"\s*\|\s*(?:继续深读|Read more):\s*wiki_read\((.+)\)\s*$")
_PROV_TAG_TAIL_RE = re.compile(
    r"\s*\[(?:Wiki关联溯源|via Wiki provenance|引用关联:[^\]]*|via edge:[^\]]*)\]\s*$"
)
_LOC_LINES_RE = re.compile(r"^L(\d+)-L(\d+)(?:\s*\((?:本节|section)\s+L\d+-L\d+\))?$")
_LOC_PAGE_RE = re.compile(r"^Page\s+(\d+)$", re.IGNORECASE)
_WIKI_BADGE_TAIL_RE = re.compile(r"\s*\[[^\]]+\]\s*$")
_WIKI_LOC_TAIL_RE = re.compile(r"\s*\((?:L(\d+)-L(\d+))?\)\s*$")
_ERRATA_LINE_RE = re.compile(r"^>\s*📌\s*\[([^\]]+)\]:\s*(.+)$")
_MEM_LINE_RE = re.compile(
    r"^-\s*\*\*\[([^|\]]+?)\s*\|\s*([^\]\s]+)\s+by\s+([^\]]+?)\]\*\*(?:\s*\(refs:\s*([^)]*)\))?:\s*(.+)$"
)
_CALLOUT_SKIP_PREFIXES = (
    "> 📄",
    "> 🖼️",
    "> 📍",
    "> 🔗",
    "> 近似/衍生副本",
    "> Near-duplicate",
)
_RM_START_RE = re.compile(r"start\s*=\s*(\d+)")
_RM_END_RE = re.compile(r"end\s*=\s*(\d+)")
_RM_PAGE_RE = re.compile(r"page_num\s*=\s*(\d+)")
_RM_SOURCE_RE = re.compile(r'source\s*=\s*"([^"]+)"')
_OTHER_MATCH_LOC_RE = re.compile(r"(?<![A-Za-z0-9_])L(\d+)-L(\d+)")


def validate_sensitive_pool_selection(selected_vaults: list[dict[str, Any]]) -> dict[str, Any]:
    """Enforce bidirectional cross-sensitive-pool isolation rules.

    Rules:
    - Local ``sensitive=True`` cannot be mixed with ANY remote vault.
    - Remote ``only_local`` or ``sensitive=True`` cannot be mixed with ANY other
      remote vault or any local ``sensitive=True`` vault.
    """
    local_sensitive = [
        v for v in selected_vaults if isinstance(v, dict) and v.get("kind") != "remote" and bool(v.get("sensitive"))
    ]
    remote_vaults = [v for v in selected_vaults if isinstance(v, dict) and v.get("kind") == "remote"]
    remote_sensitive = [
        v
        for v in remote_vaults
        if bool(v.get("sensitive")) or str(v.get("llm_egress") or "").strip().lower() == "only_local"
    ]

    if local_sensitive and remote_vaults:
        return {
            "allowed": False,
            "code": 403,
            "error": "包含敏感本地库时不可与任何远端库混问",
            "session_is_sensitive": True,
            "force_omit_query": True,
        }
    if remote_sensitive and (len(remote_vaults) > 1 or local_sensitive):
        return {
            "allowed": False,
            "code": 403,
            "error": "包含仅本机/敏感远端库时不可与其他远端库或敏感库混问",
            "session_is_sensitive": True,
            "force_omit_query": True,
        }

    is_sensitive = bool(local_sensitive or remote_sensitive)
    return {
        "allowed": True,
        "code": 200,
        "error": "",
        "session_is_sensitive": is_sensitive,
        "force_omit_query": is_sensitive,
    }


def truncate_read_lines(
    text: str,
    start: int = 1,
    max_chars: int = KB_READ_LINES_MAX_CHARS,
) -> tuple[str, int, bool, int | None]:
    """Clip line-mode read output cleanly on line boundaries up to ``max_chars``."""
    start_line = max(1, int(start or 1))
    raw = str(text or "")
    if not raw:
        return "", start_line - 1, False, None
    lines = raw.splitlines()
    if len(raw) <= max_chars:
        return raw, start_line + len(lines) - 1, False, None

    kept: list[str] = []
    used = 0
    for idx, ln in enumerate(lines):
        sep = 1 if idx > 0 else 0
        if used + sep + len(ln) <= max_chars:
            kept.append(ln)
            used += sep + len(ln)
        else:
            if not kept:
                kept.append(ln[:max_chars])
            actual_end = start_line + len(kept) - 1
            return "\n".join(kept), actual_end, True, actual_end + 1
    actual_end = start_line + len(kept) - 1
    return "\n".join(kept), actual_end, False, None


def truncate_read_outline(
    sections: list[dict[str, Any]],
    text: str,
    max_sections: int = KB_READ_OUTLINE_MAX_SECTIONS,
    max_chars: int = KB_READ_OUTLINE_MAX_CHARS,
) -> tuple[list[dict[str, Any]], str, bool]:
    """Cap outline output to ``max_sections`` and ``max_chars``."""
    secs = list(sections or [])
    truncated = False
    if len(secs) > max_sections:
        secs = secs[:max_sections]
        truncated = True

    raw = str(text or "")
    if len(raw) <= max_chars and not truncated:
        return secs, raw, False

    lines = raw.splitlines()
    if truncated and len(lines) > max_sections:
        lines = lines[:max_sections]
    kept: list[str] = []
    used = 0
    for idx, ln in enumerate(lines):
        sep = 1 if idx > 0 else 0
        if used + sep + len(ln) <= max_chars:
            kept.append(ln)
            used += sep + len(ln)
        else:
            if not kept:
                kept.append(ln[:max_chars])
            truncated = True
            break
    out_text = "\n".join(kept)
    if len(raw) > max_chars:
        truncated = True
    return secs, out_text, truncated


def _parse_primary_header(rest: str) -> dict[str, Any]:
    """Reverse-strip trailing read_more, provenance tags, and location from a [S#] header."""
    core = rest.strip()
    line_start: int | None = None
    line_end: int | None = None
    page_num: int | None = None
    windowed = False
    read_more: dict[str, Any] | None = None
    rm_source = ""
    rm_start: int | None = None
    rm_end: int | None = None
    rm_page: int | None = None

    rm_m = _READ_MORE_TAIL_RE.search(core)
    if rm_m:
        windowed = True
        rm_args = rm_m.group(1)
        core = core[: rm_m.start()].rstrip()
        src_m = _RM_SOURCE_RE.search(rm_args)
        if src_m:
            rm_source = src_m.group(1).strip()
        sm = _RM_START_RE.search(rm_args)
        em = _RM_END_RE.search(rm_args)
        pm = _RM_PAGE_RE.search(rm_args)
        if sm and em:
            rm_start, rm_end = int(sm.group(1)), int(em.group(1))
        elif pm:
            # Context markdown read_more tail emits 0-based page_num=... directly.
            rm_page = max(0, int(pm.group(1)))

    while True:
        tm = _PROV_TAG_TAIL_RE.search(core)
        if not tm:
            break
        core = core[: tm.start()].rstrip()

    if " | " in core:
        prefix, tail = core.rsplit(" | ", 1)
        tail_s = tail.strip()
        lm = _LOC_LINES_RE.match(tail_s)
        pm = _LOC_PAGE_RE.match(tail_s)
        if lm:
            line_start = int(lm.group(1))
            line_end = int(lm.group(2))
            core = prefix.strip()
        elif pm:
            # Context markdown displays 1-based Page N; convert strictly to 0-based page_num.
            page_num = max(0, int(pm.group(1)) - 1)
            core = prefix.strip()

    if " | " in core:
        source, heading = core.split(" | ", 1)
    else:
        source, heading = core, ""

    clean_source = source.strip()
    if windowed:
        eff_rm_src = rm_source or clean_source
        if rm_start is not None and rm_end is not None:
            read_more = {"source": eff_rm_src, "start": rm_start, "end": rm_end}
        elif rm_page is not None:
            read_more = {"source": eff_rm_src, "page_num": rm_page}

    return {
        "source": clean_source,
        "heading": heading.strip(),
        "line_start": line_start,
        "line_end": line_end,
        "page_num": page_num,
        "windowed": windowed,
        "read_more": read_more,
    }


def _parse_wiki_header(rest: str) -> dict[str, Any]:
    core = rest.strip()
    bm = _WIKI_BADGE_TAIL_RE.search(core)
    if bm:
        core = core[: bm.start()].rstrip()
    line_start: int | None = None
    line_end: int | None = None
    lm = _WIKI_LOC_TAIL_RE.search(core)
    if lm:
        if lm.group(1) and lm.group(2):
            line_start = int(lm.group(1))
            line_end = int(lm.group(2))
        core = core[: lm.start()].rstrip()
    if " § " in core:
        source, heading = core.split(" § ", 1)
    else:
        source, heading = core, ""
    return {
        "source": source.strip(),
        "heading": heading.strip(),
        "line_start": line_start,
        "line_end": line_end,
    }


def parse_context_markdown_fallback(markdown: str) -> dict[str, list[dict[str, Any]]]:
    """Deterministically parse legacy gateway ``context_markdown`` into structured hits."""
    wiki_hits: list[dict[str, Any]] = []
    primary_hits: list[dict[str, Any]] = []
    memory_hits: list[dict[str, Any]] = []

    current_kind = ""
    current_item: dict[str, Any] | None = None
    body_lines: list[str] = []

    def _flush() -> None:
        nonlocal current_item, body_lines
        if current_item is None:
            return
        current_item["content"] = "\n".join(body_lines).strip()
        if current_kind == "wiki":
            wiki_hits.append(current_item)
        elif current_kind == "primary":
            primary_hits.append(current_item)
        current_item = None
        body_lines = []

    for raw_line in str(markdown or "").splitlines():
        line = raw_line.rstrip()
        mw = _HDR_WIKI_RE.match(line)
        if mw:
            _flush()
            current_kind = "wiki"
            hdr = _parse_wiki_header(mw.group(1))
            current_item = {
                "source": hdr["source"],
                "heading": hdr["heading"],
                "line_start": hdr["line_start"],
                "line_end": hdr["line_end"],
                "errata_pins": [],
                "content": "",
            }
            continue

        ms = _HDR_PRIM_RE.match(line)
        if ms:
            _flush()
            current_kind = "primary"
            hdr = _parse_primary_header(ms.group(1))
            current_item = {
                "source": hdr["source"],
                "heading": hdr["heading"],
                "line_start": hdr["line_start"],
                "line_end": hdr["line_end"],
                "page_num": hdr["page_num"],
                "score": None,
                "windowed": bool(hdr.get("windowed")),
                "read_more": hdr.get("read_more"),
                "other_matches": [],
                "errata_pins": [],
                "content": "",
            }
            continue

        if line.startswith("## "):
            _flush()
            current_kind = ""
            continue

        mm = _MEM_LINE_RE.match(line)
        if mm:
            _flush()
            current_kind = ""
            nid = mm.group(1).strip()
            kind = mm.group(2).strip()
            author = mm.group(3).strip()
            refs_raw = mm.group(4) or ""
            refs = [r.strip() for r in refs_raw.split(",") if r.strip()]
            text = mm.group(5).strip()
            memory_hits.append(
                {
                    "id": nid,
                    "kind": kind,
                    "author": author,
                    "related_sources": refs,
                    "text": text,
                }
            )
            continue

        if current_item is not None:
            em = _ERRATA_LINE_RE.match(line)
            if em:
                current_item["errata_pins"].append({"id": "", "author": "", "text": em.group(2).strip()})
                continue
            if line.startswith("> 📍"):
                if current_kind == "primary":
                    for om_m in _OTHER_MATCH_LOC_RE.finditer(line):
                        s_ln = int(om_m.group(1))
                        e_ln = int(om_m.group(2))
                        if s_ln <= e_ln:
                            current_item["other_matches"].append({"start": s_ln, "end": e_ln})
                continue
            if line.startswith(_CALLOUT_SKIP_PREFIXES):
                continue
            body_lines.append(line)

    _flush()
    return {"wiki_hits": wiki_hits, "primary_hits": primary_hits, "memory_hits": memory_hits}


def _merge_errata_lists(existing: list[dict[str, str]], incoming: list[Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = list(existing)
    seen = {(str(x.get("id") or ""), str(x.get("text") or "").strip()) for x in out}
    for pin in incoming or []:
        if isinstance(pin, dict):
            pid = str(pin.get("id") or "").strip()
            author = str(pin.get("author") or "").strip()
            ptext = str(pin.get("text") or "").strip()
        else:
            pid, author, ptext = "", "", str(pin or "").strip()
        if not ptext:
            continue
        key = (pid, ptext)
        if key not in seen:
            seen.add(key)
            out.append({"id": pid, "author": author, "text": ptext})
    return out


def _merge_visual_assets(existing: list[str], incoming: list[Any], limit: int = 4) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in list(existing or []) + list(incoming or []):
        val = str(raw or "").strip()
        if not val or val in seen:
            continue
        seen.add(val)
        out.append(val)
        if len(out) >= limit:
            break
    return out


def _merge_origin_sources(existing: list[str], incoming: list[Any], limit: int = 8) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in list(existing or []) + list(incoming or []):
        val = str(raw or "").strip()
        if not val or val in seen:
            continue
        seen.add(val)
        out.append(val)
        if len(out) >= limit:
            break
    return out


class EvidencePool:
    """Thread-safe cross-vault citation registry with 0-based page_num and safe interval merge."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: list[dict[str, Any]] = []

    def _add_or_merge_unlocked(
        self,
        *,
        vault_id: str,
        vault_name: str,
        layer: str,
        source: str,
        line_start: int | None,
        line_end: int | None,
        page_num: int | None,
        note_id: str,
        heading: str,
        snippet: str,
        errata_pins: list[Any] | None = None,
        visual_assets: list[Any] | None = None,
        origin_sources: list[Any] | None = None,
        is_raw_read: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        vid = str(vault_id or "").strip()
        vname = str(vault_name or vid).strip()
        src = str(source or "").strip()
        hd = str(heading or "").strip()
        nid = str(note_id or "").strip()
        txt = apply_secret_scrub(str(snippet or "").strip())
        pins = _merge_errata_lists([], errata_pins or [])
        vis = _merge_visual_assets([], visual_assets or [])
        origs = _merge_origin_sources([], origin_sources or [])

        ls = int(line_start) if line_start is not None else None
        le = int(line_end) if line_end is not None else ls
        pn = int(page_num) if page_num is not None else None

        if layer == "memory":
            for c in self._items:
                if c["layer"] != "memory" or c["vault_id"] != vid:
                    continue
                if nid and c["note_id"] == nid:
                    c["errata_pins"] = _merge_errata_lists(c["errata_pins"], pins)
                    return dict(c), True
                if not nid and c["source"] == src and c["snippet"][:80] == txt[:80]:
                    c["errata_pins"] = _merge_errata_lists(c["errata_pins"], pins)
                    return dict(c), True
        elif ls is not None and le is not None:
            for c in self._items:
                if c["layer"] == "memory" or c["vault_id"] != vid or c["source"] != src:
                    continue
                if c["line_start"] is None:
                    continue
                old_s = int(c["line_start"])
                old_e = int(c["line_end"] if c["line_end"] is not None else old_s)
                if ls <= old_e + LINE_MERGE_GAP and le >= old_s - LINE_MERGE_GAP:
                    c["line_start"] = min(old_s, ls)
                    c["line_end"] = max(old_e, le)
                    c["errata_pins"] = _merge_errata_lists(c["errata_pins"], pins)
                    c["visual_assets"] = _merge_visual_assets(c.get("visual_assets") or [], vis)
                    c["origin_sources"] = _merge_origin_sources(c.get("origin_sources") or [], origs)
                    # Only replace snippet when raw read completely covers old range (never concat windowed text).
                    if is_raw_read and ls <= old_s and le >= old_e and txt:
                        c["snippet"] = txt
                    return dict(c), True
        elif pn is not None:
            for c in self._items:
                if c["layer"] == "memory" or c["vault_id"] != vid or c["source"] != src:
                    continue
                if c["line_start"] is None and c["page_num"] is not None and int(c["page_num"]) == pn:
                    c["errata_pins"] = _merge_errata_lists(c["errata_pins"], pins)
                    c["visual_assets"] = _merge_visual_assets(c.get("visual_assets") or [], vis)
                    c["origin_sources"] = _merge_origin_sources(c.get("origin_sources") or [], origs)
                    if is_raw_read and txt:
                        c["snippet"] = txt
                    return dict(c), True
        else:
            for c in self._items:
                if c["layer"] == "memory" or c["vault_id"] != vid or c["source"] != src:
                    continue
                if c["line_start"] is None and c["page_num"] is None and c["heading"] == hd:
                    c["errata_pins"] = _merge_errata_lists(c["errata_pins"], pins)
                    c["visual_assets"] = _merge_visual_assets(c.get("visual_assets") or [], vis)
                    c["origin_sources"] = _merge_origin_sources(c.get("origin_sources") or [], origs)
                    return dict(c), True

        entry = {
            "n": len(self._items) + 1,
            "vault_id": vid,
            "vault_name": vname,
            "layer": layer,
            "source": src,
            "line_start": ls,
            "line_end": le,
            "page_num": pn,
            "note_id": nid,
            "heading": hd,
            "snippet": txt,
            "errata_pins": pins,
            "visual_assets": vis,
            "origin_sources": origs,
        }
        self._items.append(entry)
        return dict(entry), False

    def add_context_result(
        self,
        vault_id: str,
        vault_name: str,
        result_obj: dict[str, Any],
    ) -> list[tuple[dict[str, Any], bool]]:
        added: list[tuple[dict[str, Any], bool]] = []
        with self._lock:
            for m in result_obj.get("memory_hits") or []:
                if not isinstance(m, dict):
                    continue
                src = memory_hit_source(m)
                nid = str(m.get("id") or m.get("note_id") or "").strip()
                txt = str(m.get("text") or m.get("content") or "").strip()
                kind = str(m.get("kind") or "note").strip()
                entry, merged = self._add_or_merge_unlocked(
                    vault_id=vault_id,
                    vault_name=vault_name,
                    layer="memory",
                    source=src,
                    line_start=None,
                    line_end=None,
                    page_num=None,
                    note_id=nid,
                    heading=f"记忆/{kind}",
                    snippet=txt,
                    errata_pins=m.get("errata_pins") if isinstance(m.get("errata_pins"), list) else [],
                )
                added.append((entry, merged))

            for layer, _orig_idx, item in order_wiki_and_primary_hits(
                result_obj.get("wiki_hits"),
                result_obj.get("primary_hits"),
            ):
                entry, merged = self._add_or_merge_unlocked(
                    vault_id=vault_id,
                    vault_name=vault_name,
                    layer=layer,
                    source=str(item.get("source") or ""),
                    line_start=item.get("line_start"),
                    line_end=item.get("line_end"),
                    page_num=item.get("page_num"),
                    note_id="",
                    heading=str(item.get("heading") or ""),
                    snippet=str(item.get("content") or item.get("snippet") or ""),
                    errata_pins=item.get("errata_pins") if isinstance(item.get("errata_pins"), list) else [],
                    visual_assets=item.get("visual_assets") if isinstance(item.get("visual_assets"), list) else [],
                    origin_sources=(
                        (item.get("origin_sources") if isinstance(item.get("origin_sources"), list) else None)
                        or (item.get("sources") if isinstance(item.get("sources"), list) else None)
                        if layer == "wiki"
                        else None
                    ),
                )
                added.append((entry, merged))
        return added

    def add_read_result(
        self,
        *,
        vault_id: str,
        vault_name: str,
        source: str,
        line_start: int | None,
        line_end: int | None,
        page_num: int | None,
        text: str,
        errata_pins: list[Any] | None = None,
        origin_sources: list[Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        eff_layer = "wiki" if str(source or "").startswith(("wiki/", "知识库/")) else "primary"
        with self._lock:
            return self._add_or_merge_unlocked(
                vault_id=vault_id,
                vault_name=vault_name,
                layer=eff_layer,
                source=source,
                line_start=line_start,
                line_end=line_end,
                page_num=page_num,
                note_id="",
                heading="",
                snippet=text,
                errata_pins=errata_pins,
                origin_sources=origin_sources,
                is_raw_read=True,
            )

    def add_search_result(
        self,
        vault_id: str,
        vault_name: str,
        result_obj: dict[str, Any],
        *,
        errata_by_source: dict[str, list[Any]] | None = None,
    ) -> list[tuple[dict[str, Any], bool]]:
        added: list[tuple[dict[str, Any], bool]] = []
        err_map = errata_by_source or {}
        with self._lock:
            for layer, _orig_idx, item in order_wiki_and_primary_hits(
                result_obj.get("wiki_hits"),
                result_obj.get("hits"),
            ):
                src = str(item.get("source") or "")
                raw_pins = item.get("errata_pins") if isinstance(item.get("errata_pins"), list) else []
                extra_pins = err_map.get(src) if isinstance(err_map.get(src), list) else []
                pins = list(raw_pins) + list(extra_pins)
                entry, merged = self._add_or_merge_unlocked(
                    vault_id=vault_id,
                    vault_name=vault_name,
                    layer=layer,
                    source=src,
                    line_start=item.get("line_start"),
                    line_end=item.get("line_end"),
                    page_num=item.get("page_num"),
                    note_id="",
                    heading=str(item.get("heading") or item.get("title") or ""),
                    snippet=str(item.get("snippet") or item.get("content") or ""),
                    errata_pins=pins,
                    visual_assets=item.get("visual_assets") if isinstance(item.get("visual_assets"), list) else [],
                    origin_sources=(
                        (item.get("origin_sources") if isinstance(item.get("origin_sources"), list) else None)
                        or (item.get("sources") if isinstance(item.get("sources"), list) else None)
                        if layer == "wiki"
                        else None
                    ),
                )
                added.append((entry, merged))
        return added

    def get_errata_for_source(self, vault_id: str, source: str) -> list[dict[str, str]]:
        vid = str(vault_id or "").strip()
        src = str(source or "").strip()
        with self._lock:
            merged: list[dict[str, str]] = []
            for c in self._items:
                if c["vault_id"] == vid and c["source"] == src and c.get("errata_pins"):
                    merged = _merge_errata_lists(merged, c["errata_pins"])
            return merged

    def snapshot(self) -> tuple[list[dict[str, Any]], str]:
        with self._lock:
            cits = [dict(c) for c in self._items]
        blocks = [format_evidence_entry(c, str(c.get("snippet") or "")) for c in cits]
        return cits, "\n\n".join(blocks)


class AgentToolExecutor:
    """Declarative read-only tool executor (kb_context / kb_read / kb_search) with two-phase parallel fetch + ordered commit."""

    def __init__(
        self,
        *,
        pool: EvidencePool,
        vault_meta: dict[str, dict[str, Any]],
        force_omit_query: bool = False,
        local_context_fn: Callable[[str, str, list[str] | None, int], dict[str, Any]] | None = None,
        remote_context_fn: Callable[[str, str, list[str] | None, int, bool, CancelToken], dict[str, Any]] | None = None,
        local_read_fn: Callable[[str, str, int | None, int | None, int | None, str], dict[str, Any]] | None = None,
        remote_read_fn: Callable[[str, str, int | None, int | None, int | None, str, bool, CancelToken], dict[str, Any]] | None = None,
        local_search_fn: Callable[[str, str, int, str | None], dict[str, Any]] | None = None,
        remote_search_fn: Callable[[str, str, int, str | None, bool, CancelToken], dict[str, Any]] | None = None,
        local_errata_fn: Callable[[str, str], list[dict[str, Any]]] | None = None,
        on_tool_telemetry: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.pool = pool
        self.vault_meta = {str(k): dict(v) for k, v in vault_meta.items()}
        self.force_omit_query = bool(force_omit_query)
        self._local_context_fn = local_context_fn
        self._remote_context_fn = remote_context_fn
        self._local_read_fn = local_read_fn
        self._remote_read_fn = remote_read_fn
        self._local_search_fn = local_search_fn
        self._remote_search_fn = remote_search_fn
        self._local_errata_fn = local_errata_fn
        self._on_tool_telemetry = on_tool_telemetry
        self._local_vault_locks: dict[str, threading.Lock] = {
            vid: threading.Lock()
            for vid, meta in self.vault_meta.items()
            if meta.get("kind") != "remote"
        }
        self._prepare_dispatch: dict[str, Callable[[dict[str, Any], CancelToken], dict[str, Any]]] = {
            "kb_context": self._prepare_kb_context,
            "kb_read": self._prepare_kb_read,
            "kb_search": self._prepare_kb_search,
        }
        self._commit_dispatch: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "kb_context": self._commit_kb_context,
            "kb_read": self._commit_kb_read,
            "kb_search": self._commit_kb_search,
        }

    def prepare_call(self, name: str, args: dict[str, Any], cancel_token: CancelToken) -> dict[str, Any]:
        """Phase 1 (thread-safe read-only I/O): validate & fetch without mutating EvidencePool or telemetry."""
        if name not in AGENT_ALLOWED_TOOLS or name not in self._prepare_dispatch:
            return {
                "direct_result": {
                    "tool_text": f"Error: tool '{name}' is not allowed.",
                    "error": "工具不在只读白名单内",
                    "hits_count": 0,
                },
                "record_telemetry": False,
            }
        if not isinstance(args, dict):
            return {
                "direct_result": {
                    "tool_text": "Error: tool arguments must be a JSON object.",
                    "error": "参数格式错误",
                    "hits_count": 0,
                },
                "record_telemetry": False,
            }

        vault_id = str(args.get("vault") or "").strip()
        if not vault_id or vault_id not in self.vault_meta:
            return {
                "direct_result": {
                    "tool_text": f"Error: vault '{vault_id}' is not authorized or unavailable for this session.",
                    "error": "目标知识库未授权或不可用",
                    "hits_count": 0,
                },
                "record_telemetry": False,
            }

        t0 = time.perf_counter()
        pkt = self._prepare_dispatch[name](args, cancel_token)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        pkt["tool"] = name
        pkt["vault_id"] = vault_id
        pkt["args"] = args
        pkt["elapsed_ms"] = elapsed_ms
        pkt["record_telemetry"] = True
        return pkt

    def commit_call(self, prepared: dict[str, Any]) -> dict[str, Any]:
        """Phase 2 (main thread in deterministic index order): mutate EvidencePool & emit telemetry."""
        if "direct_result" in prepared:
            res = prepared["direct_result"]
        else:
            tool_name = str(prepared.get("tool") or "")
            res = self._commit_dispatch[tool_name](prepared)

        if prepared.get("record_telemetry") and self._on_tool_telemetry is not None:
            vault_id = str(prepared.get("vault_id") or "")
            vmeta = self.vault_meta.get(vault_id, {})
            self._on_tool_telemetry(
                {
                    "tool": str(prepared.get("tool") or ""),
                    "vault_id": vault_id,
                    "args": prepared.get("args") if isinstance(prepared.get("args"), dict) else {},
                    "omit_query": self.force_omit_query or bool(vmeta.get("sensitive")),
                    "elapsed_ms": float(prepared.get("elapsed_ms") or 0.0),
                    "hits_count": int(res.get("hits_count") or 0),
                    "error": res.get("error"),
                }
            )
        return res

    def execute(self, name: str, args: dict[str, Any], cancel_token: CancelToken) -> dict[str, Any]:
        return self.commit_call(self.prepare_call(name, args, cancel_token))

    def _normalize_context_result(self, raw: dict[str, Any], *, is_remote: bool) -> dict[str, Any]:
        res = raw.get("result") if isinstance(raw.get("result"), dict) else raw
        has_structured = any(bool(res.get(k)) for k in ("wiki_hits", "primary_hits", "memory_hits"))
        if is_remote and not has_structured and str(res.get("context_markdown") or "").strip():
            parsed = parse_context_markdown_fallback(str(res["context_markdown"]))
            merged = dict(res)
            merged["wiki_hits"] = parsed["wiki_hits"]
            merged["primary_hits"] = parsed["primary_hits"]
            merged["memory_hits"] = parsed["memory_hits"]
            return merged
        return res

    def _prepare_kb_context(self, args: dict[str, Any], cancel_token: CancelToken) -> dict[str, Any]:
        vault_id = str(args.get("vault") or "").strip()
        vmeta = self.vault_meta[vault_id]
        vault_name = str(vmeta.get("name") or vault_id)
        is_remote = vmeta.get("kind") == "remote"
        question = str(args.get("question") or "").strip()
        if not question:
            return {"direct_result": {"tool_text": "Error: question is required.", "error": "缺少 question 参数", "hits_count": 0}}

        raw_focus = args.get("focus_terms")
        focus_terms: list[str] | None = None
        if isinstance(raw_focus, list):
            cleaned_ft = [str(x).strip() for x in raw_focus if str(x).strip()]
            if cleaned_ft:
                focus_terms = cleaned_ft[:8]

        try:
            if is_remote:
                if self._remote_context_fn is None:
                    raise RuntimeError("远端上下文检索回调未配置")
                raw = self._remote_context_fn(
                    vault_id, question, focus_terms, KB_CONTEXT_AGENT_MAX_TOKENS, self.force_omit_query, cancel_token
                )
            else:
                if self._local_context_fn is None:
                    raise RuntimeError("本地上下文检索回调未配置")
                lock = self._local_vault_locks.get(vault_id)
                if lock is not None:
                    with lock:
                        raw = self._local_context_fn(vault_id, question, focus_terms, KB_CONTEXT_AGENT_MAX_TOKENS)
                else:
                    raw = self._local_context_fn(vault_id, question, focus_terms, KB_CONTEXT_AGENT_MAX_TOKENS)
        except AssistantCancelled:
            raise
        except Exception as exc:
            return {"direct_result": {"tool_text": f"检索 {vault_name} 失败：{exc}", "error": str(exc), "hits_count": 0}}

        if not isinstance(raw, dict):
            return {"direct_result": {"tool_text": f"检索 {vault_name} 返回格式异常", "error": "返回格式异常", "hits_count": 0}}
        if raw.get("error"):
            err = str(raw["error"])
            return {"direct_result": {"tool_text": f"检索 {vault_name} 出错：{err}", "error": err, "hits_count": 0}}

        norm = self._normalize_context_result(raw, is_remote=is_remote)
        return {"vault_name": vault_name, "question": question, "norm": norm}

    def _commit_kb_context(self, prepared: dict[str, Any]) -> dict[str, Any]:
        vault_id = str(prepared["vault_id"])
        vault_name = str(prepared["vault_name"])
        question = str(prepared["question"])
        norm = prepared["norm"]

        ingested = self.pool.add_context_result(vault_id, vault_name, norm)
        if not ingested:
            return {
                "tool_text": f"在 {vault_name} 中未命中与「{question}」相关的片段。",
                "folded_summary": f"[kb_context] {vault_id}: 0 hits",
                "hits_count": 0,
                "citations": [],
                "read_candidates": [],
                "added_tokens": 20,
            }

        blocks: list[str] = []
        fold_refs: list[str] = []
        cits_out: list[dict[str, Any]] = []
        for cit, _merged in ingested:
            cits_out.append(cit)
            blocks.append(format_evidence_entry(cit, str(cit.get("snippet") or "")))
            loc = (
                f"L{cit['line_start']}-L{cit['line_end']}"
                if cit.get("line_start") is not None and cit.get("line_end") is not None
                else (f"Page {int(cit['page_num']) + 1}" if cit.get("page_num") is not None else "")
            )
            fold_refs.append(f"[{cit['n']}] {vault_id}:{cit['source']} {loc}".strip())

        read_candidates: list[dict[str, Any]] = []
        seen_cands: set[tuple[str, str, int | None, int | None, int | None]] = set()
        for item in norm.get("primary_hits") or []:
            if not isinstance(item, dict):
                continue
            src = str(item.get("source") or "").strip()
            if not src or src.startswith("补充/"):
                continue
            if not item.get("windowed"):
                continue
            rm = item.get("read_more") if isinstance(item.get("read_more"), dict) else None
            oms = item.get("other_matches") if isinstance(item.get("other_matches"), list) else []
            if not rm and not oms:
                continue

            raw_score = item.get("score")
            score_val: float | None = None
            if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
                f_sc = float(raw_score)
                if math.isfinite(f_sc):
                    score_val = f_sc

            for om in oms:
                if not isinstance(om, dict):
                    continue
                try:
                    om_s = int(om["start"]) if om.get("start") is not None else None
                    om_e = int(om["end"]) if om.get("end") is not None else None
                except (TypeError, ValueError):
                    continue
                if om_s is None or om_e is None or om_s < 1 or om_e < om_s:
                    continue
                key = (vault_id, src, om_s, om_e, None)
                if key in seen_cands:
                    continue
                seen_cands.add(key)
                read_candidates.append(
                    {
                        "vault_id": vault_id,
                        "source": src,
                        "start": om_s,
                        "end": om_e,
                        "page_num": None,
                        "score": score_val,
                        "kind": "other_match",
                    }
                )

            if rm:
                rm_src = str(rm.get("source") or src).strip()
                if rm_src and not rm_src.startswith("补充/"):
                    if rm.get("page_num") is not None:
                        try:
                            rm_p = max(0, int(rm["page_num"]))
                        except (TypeError, ValueError):
                            rm_p = None
                        if rm_p is not None:
                            key = (vault_id, rm_src, None, None, rm_p)
                            if key not in seen_cands:
                                seen_cands.add(key)
                                read_candidates.append(
                                    {
                                        "vault_id": vault_id,
                                        "source": rm_src,
                                        "start": None,
                                        "end": None,
                                        "page_num": rm_p,
                                        "score": score_val,
                                        "kind": "read_more",
                                    }
                                )
                    elif rm.get("start") is not None and rm.get("end") is not None:
                        try:
                            rm_s = max(1, int(rm["start"]))
                            rm_e = max(rm_s, int(rm["end"]))
                        except (TypeError, ValueError):
                            rm_s, rm_e = None, None
                        if rm_s is not None and rm_e is not None:
                            key = (vault_id, rm_src, rm_s, rm_e, None)
                            if key not in seen_cands:
                                seen_cands.add(key)
                                read_candidates.append(
                                    {
                                        "vault_id": vault_id,
                                        "source": rm_src,
                                        "start": rm_s,
                                        "end": rm_e,
                                        "page_num": None,
                                        "score": score_val,
                                        "kind": "read_more",
                                    }
                                )

        def _cand_sort_key(c: dict[str, Any]) -> tuple[int, float, int]:
            sc = c.get("score")
            has_sc = 1 if isinstance(sc, (int, float)) and not isinstance(sc, bool) else 0
            return (
                has_sc,
                float(sc) if has_sc else 0.0,
                1 if c.get("kind") == "other_match" else 0,
            )

        read_candidates.sort(key=_cand_sort_key, reverse=True)

        tool_text = "\n\n".join(blocks)
        return {
            "tool_text": tool_text,
            "folded_summary": "已入证据池（需重看请调 kb_read）：" + "；".join(fold_refs[:8]),
            "hits_count": len(cits_out),
            "citations": cits_out,
            "read_candidates": read_candidates,
            "added_tokens": estimate_tokens(tool_text),
        }

    def _prepare_kb_search(self, args: dict[str, Any], cancel_token: CancelToken) -> dict[str, Any]:
        vault_id = str(args.get("vault") or "").strip()
        vmeta = self.vault_meta[vault_id]
        vault_name = str(vmeta.get("name") or vault_id)
        is_remote = vmeta.get("kind") == "remote"
        query = str(args.get("query") or "").strip()
        if not query:
            return {"direct_result": {"tool_text": "Error: query is required.", "error": "缺少 query 参数", "hits_count": 0}}

        raw_k = args.get("k")
        try:
            k = max(1, min(int(raw_k if raw_k is not None else KB_SEARCH_DEFAULT_K), KB_SEARCH_MAX_K))
        except (TypeError, ValueError):
            k = KB_SEARCH_DEFAULT_K

        raw_kind = args.get("kind")
        kind = str(raw_kind).strip().lower() if raw_kind is not None and str(raw_kind).strip() else None
        if kind not in {None, "section", "page", "wiki"}:
            return {"direct_result": {"tool_text": f"Error: unsupported kind '{kind}'.", "error": f"不支持的 kind: {kind}", "hits_count": 0}}

        if is_remote and vmeta.get("supports_search") is False:
            return {
                "direct_result": {
                    "tool_text": f"提示：{vault_name} 所在远端网关尚未支持 /v1/search 精确关键词搜索，请改用 kb_context 检索。",
                    "folded_summary": f"[kb_search] {vault_id}（远端不支持 /v1/search）",
                    "error": "远端网关不支持 /v1/search",
                    "hits_count": 0,
                }
            }

        errata_by_source: dict[str, list[Any]] = {}
        try:
            if is_remote:
                if self._remote_search_fn is None:
                    raise RuntimeError("远端关键词搜索回调未配置")
                raw = self._remote_search_fn(
                    vault_id, query, k, kind, self.force_omit_query, cancel_token
                )
            else:
                if self._local_search_fn is None:
                    raise RuntimeError("本地关键词搜索回调未配置")
                lock = self._local_vault_locks.get(vault_id)
                if lock is not None:
                    with lock:
                        raw = self._local_search_fn(vault_id, query, k, kind)
                        if isinstance(raw, dict) and not raw.get("error") and self._local_errata_fn is not None:
                            seen_srcs: set[str] = set()
                            for bucket in (raw.get("hits") or [], raw.get("wiki_hits") or []):
                                for it in bucket:
                                    if isinstance(it, dict):
                                        s = str(it.get("source") or "").strip()
                                        if s and s not in seen_srcs:
                                            seen_srcs.add(s)
                                            pins = self._local_errata_fn(vault_id, s)
                                            if pins:
                                                errata_by_source[s] = pins
                else:
                    raw = self._local_search_fn(vault_id, query, k, kind)
                    if isinstance(raw, dict) and not raw.get("error") and self._local_errata_fn is not None:
                        seen_srcs = set()
                        for bucket in (raw.get("hits") or [], raw.get("wiki_hits") or []):
                            for it in bucket:
                                if isinstance(it, dict):
                                    s = str(it.get("source") or "").strip()
                                    if s and s not in seen_srcs:
                                        seen_srcs.add(s)
                                        pins = self._local_errata_fn(vault_id, s)
                                        if pins:
                                            errata_by_source[s] = pins
        except AssistantCancelled:
            raise
        except Exception as exc:
            msg = str(exc)
            if is_remote and ("HTTP 404" in msg or " 404" in msg):
                return {
                    "direct_result": {
                        "tool_text": f"提示：{vault_name} 所在远端网关尚未支持 /v1/search 精确关键词搜索，请改用 kb_context 检索。",
                        "folded_summary": f"[kb_search] {vault_id}（远端不支持 /v1/search）",
                        "error": "远端网关不支持 /v1/search",
                        "hits_count": 0,
                    }
                }
            return {"direct_result": {"tool_text": f"搜索 {vault_name} 失败：{msg}", "error": msg, "hits_count": 0}}

        if not isinstance(raw, dict):
            return {"direct_result": {"tool_text": f"搜索 {vault_name} 返回格式异常", "error": "返回格式异常", "hits_count": 0}}
        if raw.get("error"):
            err = str(raw["error"])
            return {"direct_result": {"tool_text": f"搜索 {vault_name} 出错：{err}", "error": err, "hits_count": 0}}

        return {
            "vault_name": vault_name,
            "query": query,
            "raw": raw,
            "errata_by_source": errata_by_source,
        }

    def _commit_kb_search(self, prepared: dict[str, Any]) -> dict[str, Any]:
        vault_id = str(prepared["vault_id"])
        vault_name = str(prepared["vault_name"])
        query = str(prepared["query"])
        raw = prepared["raw"]
        errata_by_source = prepared.get("errata_by_source") or {}

        ingested = self.pool.add_search_result(
            vault_id,
            vault_name,
            raw,
            errata_by_source=errata_by_source,
        )
        if not ingested:
            return {
                "tool_text": f"在 {vault_name} 中未搜索到包含「{query}」的条目。",
                "folded_summary": f"[kb_search] {vault_id}: 0 hits",
                "hits_count": 0,
                "citations": [],
                "added_tokens": 20,
            }

        blocks: list[str] = []
        fold_refs: list[str] = []
        cits_out: list[dict[str, Any]] = []
        for cit, _merged in ingested:
            cits_out.append(cit)
            blocks.append(format_evidence_entry(cit, str(cit.get("snippet") or "")))
            loc = (
                f"L{cit['line_start']}-L{cit['line_end']}"
                if cit.get("line_start") is not None and cit.get("line_end") is not None
                else (f"Page {int(cit['page_num']) + 1}" if cit.get("page_num") is not None else "")
            )
            fold_refs.append(f"[{cit['n']}] {vault_id}:{cit['source']} {loc}".strip())

        tool_text = "\n\n".join(blocks)
        return {
            "tool_text": tool_text,
            "folded_summary": "已入证据池（需重看请调 kb_read）：" + "；".join(fold_refs[:8]),
            "hits_count": len(cits_out),
            "citations": cits_out,
            "added_tokens": estimate_tokens(tool_text),
        }

    def _prepare_kb_read(self, args: dict[str, Any], cancel_token: CancelToken) -> dict[str, Any]:
        vault_id = str(args.get("vault") or "").strip()
        vmeta = self.vault_meta[vault_id]
        vault_name = str(vmeta.get("name") or vault_id)
        is_remote = vmeta.get("kind") == "remote"
        source = str(args.get("source") or "").strip()
        if not source:
            return {"direct_result": {"tool_text": "Error: source is required.", "error": "缺少 source 参数", "hits_count": 0}}
        if source.startswith("补充/"):
            return {
                "direct_result": {
                    "tool_text": f"提示：{source} 是工作记忆条目，并非原件文档，其内容已在检索结果中完整给出。",
                    "folded_summary": f"[kb_read] {vault_id}:{source}（记忆条目不可读原文）",
                    "error": "记忆条目不支持原文阅读",
                    "hits_count": 0,
                }
            }

        mode = str(args.get("mode") or "lines").strip().lower()
        if mode not in {"lines", "outline"}:
            mode = "lines"
        start = args.get("start")
        end = args.get("end")
        page_num = args.get("page_num")
        start_i = int(start) if start is not None else None
        end_i = int(end) if end is not None else None
        page_i = int(page_num) if page_num is not None else None

        local_pins: list[Any] | None = None
        try:
            if is_remote:
                if self._remote_read_fn is None:
                    raise RuntimeError("远端读原文回调未配置")
                raw = self._remote_read_fn(
                    vault_id, source, start_i, end_i, page_i, mode, self.force_omit_query, cancel_token
                )
            else:
                if self._local_read_fn is None:
                    raise RuntimeError("本地读原文回调未配置")
                lock = self._local_vault_locks.get(vault_id)
                if lock is not None:
                    with lock:
                        raw = self._local_read_fn(vault_id, source, start_i, end_i, page_i, mode)
                        if mode == "lines" and self._local_errata_fn is not None:
                            local_pins = self._local_errata_fn(vault_id, source)
                else:
                    raw = self._local_read_fn(vault_id, source, start_i, end_i, page_i, mode)
                    if mode == "lines" and self._local_errata_fn is not None:
                        local_pins = self._local_errata_fn(vault_id, source)
        except AssistantCancelled:
            raise
        except Exception as exc:
            return {"direct_result": {"tool_text": f"读取 {vault_name} 原文失败：{exc}", "error": str(exc), "hits_count": 0}}

        if not isinstance(raw, dict):
            return {"direct_result": {"tool_text": f"读取 {vault_name} 返回格式异常", "error": "返回格式异常", "hits_count": 0}}
        if raw.get("error"):
            err = str(raw["error"])
            return {"direct_result": {"tool_text": f"读取 {vault_name} 文档出错：{err}", "error": err, "hits_count": 0}}

        return {
            "vault_name": vault_name,
            "is_remote": is_remote,
            "source": source,
            "mode": mode,
            "start_i": start_i,
            "page_i": page_i,
            "raw": raw,
            "local_pins": local_pins,
        }

    def _commit_kb_read(self, prepared: dict[str, Any]) -> dict[str, Any]:
        vault_id = str(prepared["vault_id"])
        vault_name = str(prepared["vault_name"])
        is_remote = bool(prepared["is_remote"])
        source = str(prepared["source"])
        mode = str(prepared["mode"])
        start_i = prepared["start_i"]
        page_i = prepared["page_i"]
        raw = prepared["raw"]
        local_pins = prepared["local_pins"]

        if mode == "outline":
            secs, outline_text, trunc = truncate_read_outline(
                raw.get("sections") if isinstance(raw.get("sections"), list) else [],
                str(raw.get("text") or ""),
            )
            hdr = f"[文档提纲] ({vault_name}) {source}（共 {len(secs)} 节{'，已截断' if trunc else ''}，不占用引用编号）"
            body = apply_secret_scrub(f"{hdr}\n{outline_text}".strip())
            return {
                "tool_text": body,
                "folded_summary": f"[outline] {vault_id}:{source} ({len(secs)} sections)",
                "hits_count": len(secs),
                "citations": [],
                "added_tokens": estimate_tokens(body),
            }

        raw_text = str(raw.get("text") or "")
        if page_i is not None or raw.get("page_num") is not None:
            eff_page = int(raw.get("page_num") if raw.get("page_num") is not None else page_i)
            clipped_text = raw_text[:KB_READ_LINES_MAX_CHARS]
            was_trunc = len(raw_text) > KB_READ_LINES_MAX_CHARS
            next_start = None
            ls_out = None
            le_out = None
        else:
            eff_page = None
            req_start = int(raw.get("start") if raw.get("start") is not None else (start_i or 1))
            clipped_text, actual_end, was_trunc, next_start = truncate_read_lines(raw_text, req_start)
            ls_out = req_start
            le_out = actual_end if actual_end >= req_start else req_start

        if not is_remote and local_pins is not None:
            pins = local_pins
        else:
            pins = self.pool.get_errata_for_source(vault_id, source)

        cit, merged = self.pool.add_read_result(
            vault_id=vault_id,
            vault_name=vault_name,
            source=source,
            line_start=ls_out,
            line_end=le_out,
            page_num=eff_page,
            text=clipped_text,
            errata_pins=pins,
            origin_sources=raw.get("origin_sources") if isinstance(raw.get("origin_sources"), list) else None,
        )
        # Render tool result using current read range & snippet (not stale snippet).
        display_cit = dict(cit)
        if ls_out is not None:
            display_cit["line_start"] = ls_out
            display_cit["line_end"] = le_out
        entry_txt = format_evidence_entry(display_cit, clipped_text)
        if merged and cit.get("line_start") is not None and cit.get("line_end") is not None:
            entry_txt = f"Merged citation [{cit['n']}] (now L{cit['line_start']}-L{cit['line_end']})\n{entry_txt}"
        if was_trunc and next_start is not None:
            entry_txt += f"\n[内容已按 {KB_READ_LINES_MAX_CHARS} 字符上限截断，继续阅读请传 start={next_start}]"
        elif was_trunc:
            entry_txt += f"\n[内容已按 {KB_READ_LINES_MAX_CHARS} 字符上限截断]"

        loc = (
            f"L{cit['line_start']}-L{cit['line_end']}"
            if cit.get("line_start") is not None and cit.get("line_end") is not None
            else (f"Page {int(cit['page_num']) + 1}" if cit.get("page_num") is not None else "")
        )
        return {
            "tool_text": entry_txt,
            "folded_summary": f"[{cit['n']}] {vault_id}:{source} {loc}（已入证据池，需重看请调 kb_read）".strip(),
            "hits_count": 1,
            "citations": [cit],
            "added_tokens": estimate_tokens(entry_txt),
        }

    def fallback_retrieve_all(self, question: str, cancel_token: CancelToken) -> dict[str, Any]:
        """Degraded retrieval across all authorized vaults (isolated per-vault, round-robin pooled)."""
        errors: list[dict[str, str]] = []
        per_vault_queues: list[tuple[str, str, list[dict[str, Any]]]] = []
        for vault_id, vmeta in self.vault_meta.items():
            if cancel_token.is_cancelled:
                raise AssistantCancelled("请求已取消")
            vault_name = str(vmeta.get("name") or vault_id)
            is_remote = vmeta.get("kind") == "remote"
            try:
                if is_remote:
                    if self._remote_context_fn is None:
                        raise RuntimeError("远端上下文检索回调未配置")
                    raw = self._remote_context_fn(
                        vault_id, question, None, KB_CONTEXT_AGENT_MAX_TOKENS, self.force_omit_query, cancel_token
                    )
                else:
                    if self._local_context_fn is None:
                        raise RuntimeError("本地上下文检索回调未配置")
                    raw = self._local_context_fn(vault_id, question, None, KB_CONTEXT_AGENT_MAX_TOKENS)
                if not isinstance(raw, dict) or raw.get("error"):
                    err_msg = str(raw.get("error") if isinstance(raw, dict) else "返回格式异常")
                    errors.append({"vault": vault_id, "error": err_msg})
                    continue
                norm = self._normalize_context_result(raw, is_remote=is_remote)
                queued_items: list[dict[str, Any]] = []
                for m in norm.get("memory_hits") or []:
                    if not isinstance(m, dict):
                        continue
                    queued_items.append({
                        "layer": "memory",
                        "source": memory_hit_source(m),
                        "line_start": None,
                        "line_end": None,
                        "page_num": None,
                        "note_id": str(m.get("id") or m.get("note_id") or "").strip(),
                        "heading": f"记忆/{str(m.get('kind') or 'note').strip()}",
                        "snippet": str(m.get("text") or m.get("content") or "").strip(),
                        "errata_pins": m.get("errata_pins") if isinstance(m.get("errata_pins"), list) else [],
                        "visual_assets": [],
                        "origin_sources": None,
                    })
                for layer, _orig_idx, item in order_wiki_and_primary_hits(
                    norm.get("wiki_hits"),
                    norm.get("primary_hits"),
                ):
                    queued_items.append({
                        "layer": layer,
                        "source": str(item.get("source") or ""),
                        "line_start": item.get("line_start"),
                        "line_end": item.get("line_end"),
                        "page_num": item.get("page_num"),
                        "note_id": "",
                        "heading": str(item.get("heading") or ""),
                        "snippet": str(item.get("content") or item.get("snippet") or ""),
                        "errata_pins": item.get("errata_pins") if isinstance(item.get("errata_pins"), list) else [],
                        "visual_assets": item.get("visual_assets") if isinstance(item.get("visual_assets"), list) else [],
                        "origin_sources": (
                            (item.get("origin_sources") if isinstance(item.get("origin_sources"), list) else None)
                            or (item.get("sources") if isinstance(item.get("sources"), list) else None)
                            if layer == "wiki"
                            else None
                        ),
                    })
                if queued_items:
                    per_vault_queues.append((vault_id, vault_name, queued_items))
            except AssistantCancelled:
                raise
            except Exception as exc:
                errors.append({"vault": vault_id, "error": str(exc)})

        if per_vault_queues:
            pos = 0
            with self.pool._lock:
                while True:
                    progressed = False
                    for vault_id, vault_name, q_items in per_vault_queues:
                        if pos < len(q_items):
                            self.pool._add_or_merge_unlocked(
                                vault_id=vault_id,
                                vault_name=vault_name,
                                **q_items[pos],
                            )
                            progressed = True
                    if not progressed:
                        break
                    pos += 1

        cits, ev_text = self.pool.snapshot()
        return {
            "handled_by_pool": True,
            "citations": cits,
            "evidence_text": ev_text,
            "errors": errors,
        }
