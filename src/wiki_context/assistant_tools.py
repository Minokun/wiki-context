"""Cross-vault EvidencePool, Markdown fallback parser, and declarative two-tool executor (Step B2).

Pure Python standard library only. Enforces hard read-only whitelist,
cross-sensitive-pool isolation, 0-based page numbering, hard read truncation,
and legacy gateway Markdown fallback parsing.
"""

from __future__ import annotations

import base64
import copy
import json
import math
import os
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .assistant import (
    AGENT_ALL_ALLOWED_TOOLS,
    AGENT_ALLOWED_TOOLS,
    AGENT_DINGTALK_TOOL_NAMES,
    AGENT_WRITE_TOOLS,
    AssistantCancelled,
    CancelToken,
    estimate_tokens,
    format_evidence_entry,
    is_local_llm_url,
    memory_hit_source,
    order_wiki_and_primary_hits,
)
from .net import build_safe_llm_opener, ssl_context, validate_llm_base_url
from .state_lock import resolve_external_tool
from .sync import HttpVLMProvider
from .telemetry import apply_secret_scrub

KB_CONTEXT_AGENT_MAX_TOKENS = 1000
KB_READ_LINES_MAX_CHARS = 3000
KB_READ_OUTLINE_MAX_SECTIONS = 60
KB_READ_OUTLINE_MAX_CHARS = 3000
KB_SEARCH_DEFAULT_K = 10
KB_SEARCH_MAX_K = 20
LINE_MERGE_GAP = 3
MAX_VISUAL_IMAGE_BYTES = 4 * 1024 * 1024
VISUAL_RESIZE_THRESHOLD_BYTES = 512 * 1024
VISUAL_MAX_DIM_PX = 1280
VLM_BYPASS_TIMEOUT_SEC = 30
_SIPS_BIN = "/usr/bin/sips"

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
    - Local ``sensitive=True`` or vault-level ``only_local``/``forbid`` cannot be mixed with ANY remote vault.
    - Remote ``only_local``/``forbid`` or ``sensitive=True`` cannot be mixed with ANY other
      remote vault or any local restricted/sensitive vault.
    - A normal remote vault paired with an ``only_local``/``forbid`` token MAY mix with
      normal local vaults, returning ``200`` with ``force_omit_query=True`` and top-level
      ``llm_egress`` preserving the token's restriction level.
    """
    from .gateway import RESTRICTED_EGRESS, merge_llm_egress

    def _vault_egress_of(v: dict[str, Any]) -> str:
        raw_v = v.get("vault_llm_egress")
        if raw_v is not None and str(raw_v).strip() != "":
            return str(raw_v).strip().lower()
        return str(v.get("llm_egress") or "").strip().lower()

    def _eff_egress_of(v: dict[str, Any]) -> str:
        return str(v.get("llm_egress") or v.get("vault_llm_egress") or "").strip().lower()

    local_vaults = [v for v in selected_vaults if isinstance(v, dict) and v.get("kind") != "remote"]
    remote_vaults = [v for v in selected_vaults if isinstance(v, dict) and v.get("kind") == "remote"]
    local_restricted = [
        v for v in local_vaults
        if bool(v.get("sensitive")) or _vault_egress_of(v) in RESTRICTED_EGRESS
    ]
    remote_restricted = [
        v for v in remote_vaults
        if bool(v.get("sensitive"))
        or _vault_egress_of(v) in RESTRICTED_EGRESS
        or _eff_egress_of(v) in RESTRICTED_EGRESS
    ]

    eff_list = [_eff_egress_of(v) for v in selected_vaults if isinstance(v, dict)]
    top_egress = merge_llm_egress(
        *eff_list,
        vault_sensitive=bool(local_restricted or remote_restricted),
    )

    if local_restricted and remote_vaults:
        return {
            "allowed": False,
            "code": 403,
            "error": "包含敏感或仅本机/禁止大模型访问的本地库时不可与任何远端库混问",
            "session_is_sensitive": True,
            "force_omit_query": True,
            "llm_egress": top_egress if top_egress in RESTRICTED_EGRESS else "only_local",
        }
    if remote_restricted and (len(remote_vaults) > 1 or local_restricted):
        return {
            "allowed": False,
            "code": 403,
            "error": "包含仅本机/禁止大模型访问/敏感远端库时不可与其他远端库或敏感库混问",
            "session_is_sensitive": True,
            "force_omit_query": True,
            "llm_egress": top_egress if top_egress in RESTRICTED_EGRESS else "only_local",
        }

    is_sensitive = bool(local_restricted or remote_restricted)
    force_omit = bool(is_sensitive or top_egress in RESTRICTED_EGRESS)
    return {
        "allowed": True,
        "code": 200,
        "error": "",
        "session_is_sensitive": is_sensitive,
        "force_omit_query": force_omit,
        "llm_egress": top_egress,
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


def _merge_visual_assets(existing: list[str], incoming: list[Any], limit: int = 24) -> list[str]:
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


def _probe_image_dimensions(img_bytes: bytes) -> tuple[int, int] | None:
    """Inspect PNG, GIF, or JPEG pixel dimensions using pure stdlib."""
    data = img_bytes or b""
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return (int(w), int(h)) if w > 0 and h > 0 else None
    if len(data) >= 10 and data[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", data[6:10])
        return (int(w), int(h)) if w > 0 and h > 0 else None
    if len(data) >= 4 and data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i + 3 < n:
            if data[i] != 0xFF:
                i += 1
                continue
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 1 >= n:
                break
            seg_len = struct.unpack(">H", data[i : i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if seg_len >= 7 and i + 7 <= n:
                    h, w = struct.unpack(">HH", data[i + 3 : i + 7])
                    return (int(w), int(h)) if w > 0 and h > 0 else None
                break
            i += seg_len
    return None


def render_pdf_page_scaled(
    pdf_path: Path,
    page_num_0based: int,
    *,
    scale_to: int = VISUAL_MAX_DIM_PX,
) -> tuple[bytes | None, str]:
    """Render a 0-based PDF page to PNG scaled to ``<= scale_to`` px using pdftoppm/sips."""
    if page_num_0based < 0:
        return None, "page_num 必须 >= 0（0-based）"
    page_no = int(page_num_0based) + 1
    pdftoppm = resolve_external_tool("pdftoppm")
    with tempfile.TemporaryDirectory(prefix="wctx-vlm-pdf-") as td:
        td_path = Path(td)
        if pdftoppm:
            out_stem = td_path / f"page-{page_no:03d}"
            try:
                proc = subprocess.run(
                    [
                        pdftoppm,
                        "-png",
                        "-scale-to",
                        str(int(scale_to)),
                        "-singlefile",
                        "-f",
                        str(page_no),
                        "-l",
                        str(page_no),
                        str(pdf_path),
                        str(out_stem),
                    ],
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
                png_file = td_path / f"page-{page_no:03d}.png"
                if proc.returncode == 0 and png_file.is_file():
                    return png_file.read_bytes(), ""
            except (OSError, subprocess.TimeoutExpired) as exc:
                return None, f"pdftoppm 渲染失败: {exc}"
        if sys.platform == "darwin" and page_no == 1 and Path(_SIPS_BIN).is_file():
            png_file = td_path / "page-001.png"
            try:
                proc = subprocess.run(
                    [_SIPS_BIN, "-Z", str(int(scale_to)), "-s", "format", "png", str(pdf_path), "--out", str(png_file)],
                    capture_output=True,
                    timeout=20,
                    check=False,
                )
                if proc.returncode == 0 and png_file.is_file():
                    return png_file.read_bytes(), ""
            except (OSError, subprocess.TimeoutExpired) as exc:
                return None, f"sips 渲染 PDF 失败: {exc}"
    return None, "缺少 pdftoppm（或无法渲染指定页）"


def prepare_visual_image_bytes(
    img_bytes: bytes,
    mime: str = "image/png",
    *,
    max_dim: int = VISUAL_MAX_DIM_PX,
    max_bytes: int = MAX_VISUAL_IMAGE_BYTES,
    resize_threshold_bytes: int = VISUAL_RESIZE_THRESHOLD_BYTES,
) -> dict[str, Any]:
    """Downscale image via macOS sips without Pillow, or enforce 4 MiB / 512 KB degradation rules."""
    eff_bytes = bytes(img_bytes or b"")
    eff_mime = str(mime or "image/png").strip() or "image/png"
    dims = _probe_image_dimensions(eff_bytes)
    needs_resize = (dims is not None and max(dims) > max_dim) or (len(eff_bytes) > resize_threshold_bytes)

    resized = False
    resize_tool_missing = False
    sips_available = (sys.platform == "darwin") and Path(_SIPS_BIN).is_file()

    if sips_available:
        if needs_resize:
            ext = ".jpg" if "jpeg" in eff_mime or "jpg" in eff_mime else (".webp" if "webp" in eff_mime else ".png")
            try:
                with tempfile.TemporaryDirectory(prefix="wctx-vlm-img-") as td:
                    td_path = Path(td)
                    in_path = td_path / f"in{ext}"
                    out_path = td_path / f"out{ext}"
                    in_path.write_bytes(eff_bytes)
                    proc = subprocess.run(
                        [_SIPS_BIN, "-Z", str(int(max_dim)), str(in_path), "--out", str(out_path)],
                        capture_output=True,
                        timeout=15,
                        check=False,
                    )
                    if proc.returncode == 0 and out_path.is_file():
                        cand = out_path.read_bytes()
                        if cand and (len(cand) < len(eff_bytes) or (dims is not None and max(dims) > max_dim)):
                            eff_bytes = cand
                            resized = True
                    else:
                        resize_tool_missing = True
                    if len(eff_bytes) > max_bytes:
                        jpg_path = td_path / "out.jpg"
                        proc2 = subprocess.run(
                            [
                                _SIPS_BIN,
                                "-Z",
                                str(int(max_dim)),
                                "-s",
                                "format",
                                "jpeg",
                                "-s",
                                "formatOptions",
                                "85",
                                str(in_path),
                                "--out",
                                str(jpg_path),
                            ],
                            capture_output=True,
                            timeout=15,
                            check=False,
                        )
                        if proc2.returncode == 0 and jpg_path.is_file():
                            cand_jpg = jpg_path.read_bytes()
                            if cand_jpg and len(cand_jpg) <= max_bytes:
                                eff_bytes = cand_jpg
                                eff_mime = "image/jpeg"
                                resized = True
            except (OSError, subprocess.TimeoutExpired):
                resize_tool_missing = True
    else:
        resize_tool_missing = True

    if len(eff_bytes) > max_bytes:
        return {
            "ok": False,
            "bytes": b"",
            "mime": eff_mime,
            "resized": resized,
            "resize_tool_missing": resize_tool_missing,
            "exceeds_soft_threshold": True,
            "error": f"图片体积（{len(eff_bytes)} 字节）超过 {max_bytes} 字节（4 MiB）上限，无法发送",
        }

    return {
        "ok": True,
        "bytes": eff_bytes,
        "mime": eff_mime,
        "resized": resized,
        "resize_tool_missing": resize_tool_missing,
        "exceeds_soft_threshold": len(eff_bytes) > resize_threshold_bytes,
        "error": "",
    }


def _invoke_vlm_bypass(
    provider: Any,
    img_bytes: bytes,
    mime: str,
    *,
    focus_question: str = "",
) -> str:
    """Invoke HttpVLMProvider (timeout=30s) to produce structured text/Mermaid visual observation."""
    if hasattr(provider, "timeout_sec"):
        try:
            provider.timeout_sec = VLM_BYPASS_TIMEOUT_SEC
        except Exception:
            pass

    fq = str(focus_question or "").strip()
    is_real_http_vlm = isinstance(provider, HttpVLMProvider) and (
        type(provider).caption_image is HttpVLMProvider.caption_image
    )
    if fq and is_real_http_vlm:
        b64 = base64.b64encode(img_bytes).decode("ascii")
        prompt = (
            "请结合用户聚焦问题准确提取这张技术图/扫描页中的全部可见文字、数值、表格单元格、组件名称、"
            "连接关系，若是架构图/流程图请额外输出简洁 Mermaid 代码块。\n"
            f"聚焦问题：{fq}"
        )
        if provider.protocol == "anthropic":
            endpoint = validate_llm_base_url(f"{provider.base_url}/messages")
            payload = json.dumps(
                {
                    "model": provider.model,
                    "max_tokens": 1500,
                    "temperature": 0.0,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}},
                                {"type": "text", "text": prompt},
                            ],
                        }
                    ],
                },
                ensure_ascii=False,
            ).encode("utf-8")
            headers = {"Content-Type": "application/json", "anthropic-version": "2023-06-01"}
            if provider.api_key:
                headers["x-api-key"] = provider.api_key
        else:
            endpoint = validate_llm_base_url(f"{provider.base_url}/chat/completions")
            payload = json.dumps(
                {
                    "model": provider.model,
                    "temperature": 0.0,
                    "max_tokens": 1500,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": prompt},
                                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                            ],
                        }
                    ],
                },
                ensure_ascii=False,
            ).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            if provider.api_key:
                headers["Authorization"] = f"Bearer {provider.api_key}"
        req = urllib.request.Request(endpoint, data=payload, headers=headers, method="POST")
        opener, _pinned_ip = build_safe_llm_opener(
            endpoint,
            require_loopback=bool(getattr(provider, "require_loopback", False)),
            ssl_ctx=ssl_context(),
        )
        with opener.open(req, timeout=VLM_BYPASS_TIMEOUT_SEC) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        if provider.protocol == "anthropic":
            blocks = body.get("content") or []
            return "\n".join(
                str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"
            ).strip()
        choices = body.get("choices") or []
        if choices:
            return str((choices[0].get("message") or {}).get("content") or "").strip()
        return ""

    ext = ".jpg" if "jpeg" in mime or "jpg" in mime else (".webp" if "webp" in mime else ".png")
    with tempfile.TemporaryDirectory(prefix="wctx-vlm-cap-") as td:
        img_p = Path(td) / f"figure{ext}"
        img_p.write_bytes(img_bytes)
        if hasattr(provider, "caption_image"):
            return str(provider.caption_image(img_p) or "").strip()
        if callable(provider):
            return str(provider(img_p, fq) or "").strip()
    return ""


class EvidencePool:
    """Thread-safe cross-vault citation registry with 0-based page_num and safe interval merge."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: list[dict[str, Any]] = []
        self._next_n: int = 1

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
            "n": self._next_n,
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
        self._next_n += 1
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
        visual_assets: list[Any] | None = None,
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
                visual_assets=visual_assets,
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

    def add_dingtalk_result(
        self,
        *,
        vault_id: str,
        vault_name: str,
        source: str,
        heading: str,
        snippet: str,
        external_url: str = "",
    ) -> tuple[dict[str, Any], bool]:
        clipped = apply_secret_scrub(str(snippet or "").strip())
        if len(clipped) > KB_READ_LINES_MAX_CHARS:
            clipped = clipped[:KB_READ_LINES_MAX_CHARS]
        with self._lock:
            entry, merged = self._add_or_merge_unlocked(
                vault_id=vault_id or "__dingtalk_live__",
                vault_name=vault_name or "钉钉实时",
                layer="primary",
                source=source or "dingtalk://live",
                line_start=None,
                line_end=None,
                page_num=None,
                note_id="",
                heading=heading,
                snippet=clipped,
            )
            ext = str(external_url or "").strip()
            if ext:
                entry["external_url"] = ext
                for item in self._items:
                    if item["n"] == entry["n"]:
                        item["external_url"] = ext
                        break
            return entry, merged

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

    def to_snapshot(self) -> dict[str, Any]:
        """Serialize EvidencePool state for cross-turn hydration."""
        with self._lock:
            return {
                "version": 1,
                "next_n": self._next_n,
                "items": [copy.deepcopy(c) for c in self._items],
            }

    @classmethod
    def from_snapshot(cls, snapshot: dict[str, Any] | list[dict[str, Any]] | None) -> EvidencePool:
        """Hydrate EvidencePool from a serialized snapshot so new entries start at M+1."""
        pool = cls()
        if not snapshot:
            return pool
        raw_items = snapshot.get("items") if isinstance(snapshot, dict) else snapshot
        if not isinstance(raw_items, list):
            raw_items = []
        max_n = 0
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            try:
                n_val = int(raw.get("n") or (max_n + 1))
            except (TypeError, ValueError):
                n_val = max_n + 1
            if n_val <= 0:
                n_val = max_n + 1
            max_n = max(max_n, n_val)
            ls = int(raw["line_start"]) if raw.get("line_start") is not None else None
            le = int(raw["line_end"]) if raw.get("line_end") is not None else ls
            pn = int(raw["page_num"]) if raw.get("page_num") is not None else None
            item = {
                "n": n_val,
                "vault_id": str(raw.get("vault_id") or "").strip(),
                "vault_name": str(raw.get("vault_name") or raw.get("vault_id") or "").strip(),
                "layer": str(raw.get("layer") or "primary").strip() or "primary",
                "source": str(raw.get("source") or "").strip(),
                "line_start": ls,
                "line_end": le,
                "page_num": pn,
                "note_id": str(raw.get("note_id") or "").strip(),
                "heading": str(raw.get("heading") or "").strip(),
                "snippet": apply_secret_scrub(str(raw.get("snippet") or "").strip()),
                "errata_pins": _merge_errata_lists(
                    [], raw.get("errata_pins") if isinstance(raw.get("errata_pins"), list) else []
                ),
                "visual_assets": _merge_visual_assets(
                    [], raw.get("visual_assets") if isinstance(raw.get("visual_assets"), list) else []
                ),
                "origin_sources": _merge_origin_sources(
                    [], raw.get("origin_sources") if isinstance(raw.get("origin_sources"), list) else []
                ),
            }
            pool._items.append(item)
        raw_next = snapshot.get("next_n") if isinstance(snapshot, dict) else None
        try:
            next_hint = int(raw_next) if raw_next is not None else 1
        except (TypeError, ValueError):
            next_hint = 1
        pool._next_n = max(max_n + 1, next_hint, 1)
        return pool


class AgentToolExecutor:
    """Declarative tool executor (kb_* / visual / studio) with two-phase parallel fetch + ordered serial commit."""

    def __init__(
        self,
        *,
        pool: EvidencePool,
        vault_meta: dict[str, dict[str, Any]],
        force_omit_query: bool = False,
        session_is_sensitive: bool | None = None,
        supports_vision: bool = False,
        vlm_ready: bool = False,
        effective_vlm_base_url: str = "",
        vlm_provider: Any = None,
        vlm_config: dict[str, Any] | None = None,
        allowed_tools: frozenset[str] | set[str] | None = None,
        local_context_fn: Callable[[str, str, list[str] | None, int], dict[str, Any]] | None = None,
        remote_context_fn: Callable[[str, str, list[str] | None, int, bool, CancelToken], dict[str, Any]] | None = None,
        local_read_fn: Callable[[str, str, int | None, int | None, int | None, str], dict[str, Any]] | None = None,
        remote_read_fn: Callable[[str, str, int | None, int | None, int | None, str, bool, CancelToken], dict[str, Any]] | None = None,
        local_search_fn: Callable[[str, str, int, str | None], dict[str, Any]] | None = None,
        remote_search_fn: Callable[[str, str, int, str | None, bool, CancelToken], dict[str, Any]] | None = None,
        local_errata_fn: Callable[[str, str], list[dict[str, Any]]] | None = None,
        local_visual_fn: Callable[[str, str, str | None, int | None], Any] | None = None,
        remote_visual_fn: Callable[[str, str, str | None, int | None, bool, CancelToken], Any] | None = None,
        main_llm_base_url: str = "",
        office_inspect_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        doc_draft_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        doc_patch_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        office_build_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        office_patch_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        dingtalk_live_fn: Callable[[str, dict[str, Any], CancelToken], dict[str, Any]] | None = None,
        dingtalk_profile_label: str = "",
        on_tool_telemetry: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.pool = pool
        self.vault_meta = {str(k): dict(v) for k, v in vault_meta.items()}
        self.force_omit_query = bool(force_omit_query)
        self.session_is_sensitive = (
            bool(session_is_sensitive)
            if session_is_sensitive is not None
            else (bool(force_omit_query) or any(bool(m.get("sensitive")) for m in self.vault_meta.values()))
        )
        self.supports_vision = bool(supports_vision)
        self.vlm_ready = bool(vlm_ready)
        self._vlm_config = dict(vlm_config) if isinstance(vlm_config, dict) else {}
        self._vlm_provider = vlm_provider
        self._effective_vlm_base_url = str(effective_vlm_base_url or "").strip()
        self._main_llm_base_url = str(main_llm_base_url or "").strip()
        self._allowed_tools = (
            frozenset(allowed_tools) if allowed_tools is not None else AGENT_ALL_ALLOWED_TOOLS
        )
        self._local_context_fn = local_context_fn
        self._remote_context_fn = remote_context_fn
        self._local_read_fn = local_read_fn
        self._remote_read_fn = remote_read_fn
        self._local_search_fn = local_search_fn
        self._remote_search_fn = remote_search_fn
        self._local_errata_fn = local_errata_fn
        self._local_visual_fn = local_visual_fn
        self._remote_visual_fn = remote_visual_fn
        self._office_inspect_fn = office_inspect_fn
        self._dingtalk_live_fn = dingtalk_live_fn
        self._dingtalk_profile_label = str(dingtalk_profile_label or "").strip()
        self._write_handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]] | None] = {
            "doc_draft": doc_draft_fn,
            "doc_patch": doc_patch_fn,
            "office_build": office_build_fn,
            "office_patch": office_patch_fn,
        }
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
            "kb_inspect_visual": self._prepare_kb_inspect_visual,
            "office_inspect": self._prepare_office_inspect,
            "doc_draft": lambda a, c: self._prepare_write_tool("doc_draft", a, c),
            "doc_patch": lambda a, c: self._prepare_write_tool("doc_patch", a, c),
            "office_build": lambda a, c: self._prepare_write_tool("office_build", a, c),
            "office_patch": lambda a, c: self._prepare_write_tool("office_patch", a, c),
            "dt_chat_search": lambda a, c: self._prepare_dingtalk_tool("dt_chat_search", a, c),
            "dt_aisearch": lambda a, c: self._prepare_dingtalk_tool("dt_aisearch", a, c),
            "dt_doc_read": lambda a, c: self._prepare_dingtalk_tool("dt_doc_read", a, c),
            "dt_minutes_read": lambda a, c: self._prepare_dingtalk_tool("dt_minutes_read", a, c),
        }
        self._commit_dispatch: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "kb_context": self._commit_kb_context,
            "kb_read": self._commit_kb_read,
            "kb_search": self._commit_kb_search,
            "kb_inspect_visual": self._commit_kb_inspect_visual,
            "office_inspect": self._commit_office_inspect,
            "doc_draft": self._commit_write_tool,
            "doc_patch": self._commit_write_tool,
            "office_build": self._commit_write_tool,
            "office_patch": self._commit_write_tool,
            "dt_chat_search": self._commit_dingtalk_tool,
            "dt_aisearch": self._commit_dingtalk_tool,
            "dt_doc_read": self._commit_dingtalk_tool,
            "dt_minutes_read": self._commit_dingtalk_tool,
        }

    def _resolve_effective_vlm_base_url(self) -> str:
        if self._effective_vlm_base_url:
            return self._effective_vlm_base_url
        if self._vlm_provider is not None:
            b = str(getattr(self._vlm_provider, "base_url", "") or "").strip()
            if b:
                return b
        if self._vlm_config:
            if self.supports_vision:
                return str(self._vlm_config.get("base_url") or self._vlm_config.get("vlm_base_url") or "").strip()
            return str(self._vlm_config.get("vlm_base_url") or self._vlm_config.get("base_url") or "").strip()
        return ""

    def _get_vlm_provider(self) -> Any:
        if self._vlm_provider is not None:
            return self._vlm_provider
        if self._vlm_config:
            v_model = str(self._vlm_config.get("vlm_model") or "").strip()
            v_base = str(self._vlm_config.get("vlm_base_url") or self._vlm_config.get("base_url") or "").strip()
            v_proto = str(self._vlm_config.get("vlm_protocol") or "openai").strip().lower()
            v_key = str(self._vlm_config.get("vlm_api_key") or self._vlm_config.get("api_key") or "").strip()
            if v_model and v_base:
                try:
                    self._vlm_provider = HttpVLMProvider(
                        model=v_model,
                        api_key=v_key,
                        base_url=v_base,
                        protocol=v_proto,
                        timeout_sec=VLM_BYPASS_TIMEOUT_SEC,
                    )
                    return self._vlm_provider
                except ValueError:
                    return None
        return None

    def prepare_call(self, name: str, args: dict[str, Any], cancel_token: CancelToken) -> dict[str, Any]:
        """Phase 1 (thread-safe read-only I/O or write-param validation): never mutates pool or workspace."""
        if name not in self._allowed_tools or name not in self._prepare_dispatch:
            return {
                "direct_result": {
                    "tool_text": f"Error: tool '{name}' is not allowed.",
                    "error": "工具不在白名单内",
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
        source_val = str(args.get("source") or "").strip()
        requires_vault = name in (AGENT_ALLOWED_TOOLS | {"kb_inspect_visual"}) or (
            name in {"office_inspect", "office_build"} and bool(source_val)
        )
        if name in AGENT_DINGTALK_TOOL_NAMES:
            requires_vault = False
        if requires_vault:
            if not vault_id or vault_id not in self.vault_meta:
                return {
                    "direct_result": {
                        "tool_text": f"Error: vault '{vault_id}' is not authorized or unavailable for this session.",
                        "error": "目标知识库未授权或不可用",
                        "hits_count": 0,
                    },
                    "record_telemetry": False,
                }
        elif vault_id and name not in AGENT_DINGTALK_TOOL_NAMES and vault_id not in self.vault_meta:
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
        mode = str(prepared["mode"])
        start_i = prepared["start_i"]
        page_i = prepared["page_i"]
        raw = prepared["raw"]
        source = (str(raw.get("source") or "").strip() if isinstance(raw, dict) else "") or str(prepared["source"])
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
            visual_assets=raw.get("visual_assets") if isinstance(raw.get("visual_assets"), list) else None,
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

    @staticmethod
    def _evaluate_visual_egress(
        target_url: str,
        *,
        vault_egress: str,
        eff_egress: str,
        is_sensitive: bool,
        undeclared_confirmed: bool,
        is_remote: bool,
    ) -> str | None:
        """Fail-closed egress policy check for visual inspection (both pre-fetch and post-fetch/pre-LLM)."""
        valid_vals = {"allow", "only_local", "forbid", "undeclared"}
        v_eg = str(vault_egress or "").strip().lower()
        e_eg = str(eff_egress or "").strip().lower()
        if is_remote and (v_eg not in valid_vals or e_eg not in valid_vals):
            return "远端视觉响应缺失有效 egress 策略元数据，已按 fail-closed 拒绝 (403)"
        if e_eg == "forbid" or v_eg == "forbid":
            return "该知识库策略禁止向大模型发送图像 (forbid, 403)"
        if e_eg == "undeclared" and not undeclared_confirmed:
            return "该远端知识库未声明云端大模型访问策略 (undeclared, 403)"
        if is_sensitive or e_eg == "only_local" or v_eg == "only_local":
            if not target_url or not is_local_llm_url(target_url):
                return "敏感会话/仅本机知识库禁止将图片发送至非本机回环大模型 (403)"
        return None

    def _prepare_kb_inspect_visual(self, args: dict[str, Any], cancel_token: CancelToken) -> dict[str, Any]:
        from .gateway import RESTRICTED_EGRESS, merge_llm_egress

        vault_id = str(args.get("vault") or "").strip()
        vmeta = self.vault_meta[vault_id]
        vault_name = str(vmeta.get("name") or vault_id)
        is_remote = vmeta.get("kind") == "remote"

        source = str(args.get("source") or "").strip().replace("\\", "/")
        if not source or ".." in source.split("/"):
            return {"direct_result": {"tool_text": "Error: invalid source path.", "error": "无效的 source 路径", "hits_count": 0}}
        if source.startswith("补充/"):
            return {"direct_result": {"tool_text": "Error: memory entry has no visual asset.", "error": "记忆条目不支持读图", "hits_count": 0}}

        raw_page = args.get("page_num")
        page_num: int | None = None
        if raw_page is not None:
            try:
                page_num = int(raw_page)
            except (TypeError, ValueError):
                return {"direct_result": {"tool_text": "Error: page_num must be a 0-based integer.", "error": "page_num 必须为 0 基整数", "hits_count": 0}}
            if page_num < 0:
                return {"direct_result": {"tool_text": "Error: page_num must be >= 0 (0-based).", "error": "page_num 必须 >= 0", "hits_count": 0}}

        req_asset = str(args.get("asset") or "").strip()
        is_rp_text_export = source.lower().endswith(".rp") and (
            req_asset.lower().endswith((".svg", ".html"))
            or req_asset.lower() in {"svg", "html"}
        )

        is_sens = bool(self.session_is_sensitive or vmeta.get("sensitive") or self.force_omit_query)
        eff_vlm_url = self._resolve_effective_vlm_base_url()
        vlm_prov = self._get_vlm_provider()
        can_vlm_bypass = bool(self.vlm_ready and vlm_prov is not None)
        initial_target_url = (
            eff_vlm_url
            if (not self.supports_vision and can_vlm_bypass)
            else (self._main_llm_base_url or eff_vlm_url)
        )
        pre_vault_eg = str(vmeta.get("vault_llm_egress") or vmeta.get("llm_egress") or ("only_local" if vmeta.get("sensitive") else ("undeclared" if is_remote else "allow"))).strip().lower()
        pre_eff_eg = str(vmeta.get("llm_egress") or pre_vault_eg).strip().lower()
        undeclared_confirmed = bool(vmeta.get("undeclared_confirmed", False))

        # Point 1: Pre-fetch egress fence
        if is_remote:
            if not vmeta.get("supports_visual"):
                return {
                    "direct_result": {
                        "tool_text": f"Error (403): 远端知识库 '{vault_name}' 不支持或未授权 kb_inspect_visual 读图。",
                        "error": "远端库不支持或未授权读图",
                        "code": 403,
                        "hits_count": 0,
                    }
                }
            if self._remote_visual_fn is None:
                return {
                    "direct_result": {
                        "tool_text": f"Error (403): 远端知识库 '{vault_name}' 未配置远程读图通道。",
                        "error": "未配置 remote_visual_fn",
                        "code": 403,
                        "hits_count": 0,
                    }
                }
            if not is_rp_text_export:
                pre_deny = self._evaluate_visual_egress(
                    initial_target_url,
                    vault_egress=pre_vault_eg,
                    eff_egress=pre_eff_eg,
                    is_sensitive=is_sens,
                    undeclared_confirmed=undeclared_confirmed,
                    is_remote=True,
                )
                if pre_deny:
                    return {
                        "direct_result": {
                            "tool_text": f"Error (403): {pre_deny}",
                            "error": pre_deny,
                            "code": 403,
                            "hits_count": 0,
                        }
                    }
        elif not is_rp_text_export and is_sens and (not initial_target_url or not is_local_llm_url(initial_target_url)):
            return {
                "direct_result": {
                    "tool_text": "Error (403): 敏感会话/敏感知识库禁止将图片发送至非本机回环大模型。",
                    "error": "敏感库禁止向非本机模型发送图片 (403)",
                    "code": 403,
                    "hits_count": 0,
                }
            }

        if not is_rp_text_export and not self.supports_vision and not can_vlm_bypass:
            return {
                "direct_result": {
                    "tool_text": "Error: 当前未配置支持视觉的主模型或独立 VLM 旁路，无法读取图像。",
                    "error": "未配置视觉模型或 VLM 旁路",
                    "hits_count": 0,
                }
            }

        eff_asset = req_asset or (f"page-{page_num + 1:03d}.png" if page_num is not None else "")
        focus_question = str(args.get("focus_question") or "").strip()

        if is_remote:
            assert self._remote_visual_fn is not None
            omit_q = bool(self.force_omit_query or is_sens or pre_eff_eg in RESTRICTED_EGRESS)
            try:
                raw = self._remote_visual_fn(vault_id, source, eff_asset or None, page_num, omit_q, cancel_token)
            except AssistantCancelled:
                raise
            except Exception as exc:
                return {"direct_result": {"tool_text": f"读取远端视觉资产失败：{exc}", "error": str(exc), "hits_count": 0}}
        else:
            if self._local_visual_fn is None:
                return {"direct_result": {"tool_text": "Error: local_visual_fn is not configured.", "error": "本地视觉读取回调未配置", "hits_count": 0}}
            try:
                lock = self._local_vault_locks.get(vault_id)
                if lock is not None:
                    with lock:
                        raw = self._local_visual_fn(vault_id, source, eff_asset or None, page_num)
                else:
                    raw = self._local_visual_fn(vault_id, source, eff_asset or None, page_num)
            except AssistantCancelled:
                raise
            except Exception as exc:
                return {"direct_result": {"tool_text": f"读取视觉资产失败：{exc}", "error": str(exc), "hits_count": 0}}

        if isinstance(raw, tuple) and len(raw) == 2:
            raw = raw[0]

        img_bytes: bytes | None = None
        mime = "image/png"
        asset_id = eff_asset or Path(source).name
        meta_info: dict[str, Any] = {}

        if isinstance(raw, dict):
            if raw.get("code") == "VISUAL_BUSY":
                return {
                    "direct_result": {
                        "tool_text": "远端视觉渲染繁忙 (429 VISUAL_BUSY)，请稍后重试或改用文字检索。",
                        "error": "VISUAL_BUSY",
                        "code": 429,
                        "hits_count": 0,
                    }
                }
            if raw.get("error"):
                err_s = str(raw["error"])
                return {"direct_result": {"tool_text": f"读取视觉资产出错：{err_s}", "error": err_s, "hits_count": 0}}
            if raw.get("pdf_path"):
                rendered, r_err = render_pdf_page_scaled(Path(str(raw["pdf_path"])), page_num or 0, scale_to=VISUAL_MAX_DIM_PX)
                if rendered is None:
                    return {"direct_result": {"tool_text": f"PDF 渲染失败：{r_err}", "error": r_err, "hits_count": 0}}
                img_bytes = rendered
                mime = "image/png"
                asset_id = eff_asset or f"page-{(page_num or 0) + 1:03d}.png"
            elif raw.get("image_path"):
                img_p = Path(str(raw["image_path"]))
                if not img_p.is_file():
                    return {"direct_result": {"tool_text": "Error: image file not found.", "error": "图片文件不存在", "hits_count": 0}}
                img_bytes = img_p.read_bytes()
                mime = str(raw.get("mime") or "image/png")
                asset_id = str(raw.get("asset") or img_p.name)
            elif isinstance(raw.get("image_bytes"), (bytes, bytearray)):
                img_bytes = bytes(raw["image_bytes"])
                mime = str(raw.get("mime") or "image/png")
                asset_id = str(raw.get("asset") or asset_id)
            elif raw.get("data"):
                img_bytes = base64.b64decode(str(raw["data"]))
                mime = str(raw.get("mime") or raw.get("mimeType") or "image/png")
                asset_id = str(raw.get("asset") or asset_id)
            meta_info = {k: v for k, v in raw.items() if k not in {"image_bytes", "data"}}
        elif isinstance(raw, list):
            for blk in raw:
                if not isinstance(blk, dict):
                    continue
                if blk.get("type") == "text" and blk.get("text"):
                    try:
                        parsed_m = json.loads(str(blk["text"]))
                        if isinstance(parsed_m, dict):
                            meta_info.update(parsed_m)
                    except ValueError:
                        pass
                elif blk.get("type") == "image" and blk.get("data"):
                    img_bytes = base64.b64decode(str(blk["data"]))
                    mime = str(blk.get("mimeType") or blk.get("mime") or "image/png")
            if meta_info.get("asset"):
                asset_id = str(meta_info["asset"])
            if meta_info.get("page_num") is not None and page_num is None:
                try:
                    page_num = int(meta_info["page_num"])
                except (TypeError, ValueError):
                    pass

        if not img_bytes:
            if isinstance(raw, list):
                text_parts = [
                    str(blk.get("text") or "")
                    for blk in raw
                    if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text")
                ]
                if text_parts:
                    joined = "\n\n".join(text_parts)
                    if len(joined) > 60000:
                        joined = joined[:60000] + "\n...（内容较长已截断，建议通过控制台「导出离线 HTML/SVG」或 `wctx rp-export` 获取完整文件）"
                    return {
                        "direct_result": {
                            "tool_text": joined,
                            "hits_count": 1,
                        }
                    }
            return {"direct_result": {"tool_text": f"未找到 {source} 的可用视觉图像。", "error": "无可用图像数据", "hits_count": 0}}

        prep = prepare_visual_image_bytes(img_bytes, mime)
        if not prep["ok"]:
            return {"direct_result": {"tool_text": f"Error: {prep['error']}", "error": prep["error"], "hits_count": 0}}

        eff_bytes = prep["bytes"]
        eff_mime = prep["mime"]

        # Route to independent VLM bypass when main model lacks vision, OR when no resizer is present and > 512 KB.
        use_vlm_bypass = (not self.supports_vision and can_vlm_bypass) or (
            prep["resize_tool_missing"] and prep["exceeds_soft_threshold"] and can_vlm_bypass
        )
        # Point 2: Post-fetch / Pre-LLM egress fence (fail closed on missing live egress meta or mid-turn tightening)
        if is_remote and not is_rp_text_export:
            live_v_eg = meta_info.get("vault_llm_egress")
            live_e_eg = meta_info.get("llm_egress")
            if not isinstance(live_v_eg, str) or not isinstance(live_e_eg, str):
                # Discard fetched image bytes before any LLM/VLM egress
                img_bytes = None
                eff_bytes = b""
                return {
                    "direct_result": {
                        "tool_text": "Error (403): 远端视觉响应缺失实时 egress 策略元数据，已拒绝发送图像至大模型。",
                        "error": "缺失实时 egress 元数据 (403)",
                        "code": 403,
                        "hits_count": 0,
                    }
                }
            merged_eff = merge_llm_egress(pre_eff_eg, live_e_eg)
            merged_v = merge_llm_egress(pre_vault_eg, live_v_eg)
            live_sens = is_sens or bool(meta_info.get("sensitive") is True)
            final_target_url = eff_vlm_url if use_vlm_bypass else (self._main_llm_base_url or eff_vlm_url)
            post_deny = self._evaluate_visual_egress(
                final_target_url,
                vault_egress=merged_v,
                eff_egress=merged_eff,
                is_sensitive=live_sens,
                undeclared_confirmed=undeclared_confirmed,
                is_remote=True,
            )
            if post_deny:
                img_bytes = None
                eff_bytes = b""
                return {
                    "direct_result": {
                        "tool_text": f"Error (403): {post_deny}",
                        "error": post_deny,
                        "code": 403,
                        "hits_count": 0,
                    }
                }

        if use_vlm_bypass:
            if cancel_token.is_cancelled:
                raise AssistantCancelled("请求已取消")
            try:
                obs_text = _invoke_vlm_bypass(vlm_prov, eff_bytes, eff_mime, focus_question=focus_question)
            except Exception as exc:
                return {"direct_result": {"tool_text": f"独立视觉模型解析失败：{exc}", "error": str(exc), "hits_count": 0}}
            if not obs_text:
                return {"direct_result": {"tool_text": f"独立视觉模型未能从 {source}/{asset_id} 提取有效内容。", "error": "VLM 返回空观察", "hits_count": 0}}
            return {
                "vault_name": vault_name,
                "source": source,
                "asset": asset_id,
                "page_num": page_num,
                "mode": "vlm_bypass",
                "observation": apply_secret_scrub(obs_text),
                "meta": meta_info,
                "hint_note": "",
            }

        b64_out = base64.b64encode(eff_bytes).decode("ascii")
        hint_note = ""
        if prep["resize_tool_missing"] and prep["exceeds_soft_threshold"]:
            size_kb = max(1, len(eff_bytes) // 1024)
            hint_note = f"[提示: 缺少系统缩放工具，原图体积 {size_kb} KB（超过 512 KB），已按原图发送]"
        return {
            "vault_name": vault_name,
            "source": source,
            "asset": asset_id,
            "page_num": page_num,
            "mode": "multimodal",
            "mime": eff_mime,
            "b64": b64_out,
            "bytes_len": len(eff_bytes),
            "meta": meta_info,
            "hint_note": hint_note,
        }

    def _commit_kb_inspect_visual(self, prepared: dict[str, Any]) -> dict[str, Any]:
        vault_id = str(prepared["vault_id"])
        vault_name = str(prepared["vault_name"])
        source = str(prepared["source"])
        asset_id = str(prepared["asset"])
        page_num = prepared.get("page_num")
        mode = str(prepared.get("mode") or "multimodal")
        hint_note = str(prepared.get("hint_note") or "").strip()

        if mode == "vlm_bypass":
            obs = str(prepared.get("observation") or "").strip()
            snippet_txt = f"[视觉观察 {asset_id}]\n{obs}"
            cit, _merged = self.pool.add_read_result(
                vault_id=vault_id,
                vault_name=vault_name,
                source=source,
                line_start=None,
                line_end=None,
                page_num=page_num,
                text=snippet_txt,
                visual_assets=[asset_id],
            )
            entry_txt = format_evidence_entry(cit, snippet_txt)
            return {
                "tool_text": entry_txt,
                "folded_summary": f"[{cit['n']}] {vault_id}:{source}/{asset_id}（VLM视觉观察已入证据池）",
                "hits_count": 1,
                "citations": [cit],
                "images": [],
                "added_tokens": estimate_tokens(entry_txt),
            }

        meta_note = f"[视觉原图已加载: {source}/{asset_id}]"
        if hint_note:
            meta_note = f"{meta_note}\n{hint_note}"
        cit, _merged = self.pool.add_read_result(
            vault_id=vault_id,
            vault_name=vault_name,
            source=source,
            line_start=None,
            line_end=None,
            page_num=page_num,
            text=meta_note,
            visual_assets=[asset_id],
        )
        entry_txt = format_evidence_entry(cit, meta_note)
        return {
            "tool_text": entry_txt,
            "folded_summary": f"[{cit['n']}] [图像已折叠: {source}/{asset_id}]",
            "hits_count": 1,
            "citations": [cit],
            "images": [
                {
                    "source": source,
                    "asset": asset_id,
                    "mime": str(prepared["mime"]),
                    "b64": str(prepared["b64"]),
                    "page_num": page_num,
                }
            ],
            "added_tokens": estimate_tokens(entry_txt),
        }

    def _prepare_office_inspect(self, args: dict[str, Any], cancel_token: CancelToken) -> dict[str, Any]:
        if cancel_token.is_cancelled:
            raise AssistantCancelled("请求已取消")
        source = str(args.get("source") or "").strip()
        artifact_id = str(args.get("artifact_id") or "").strip()
        if not source and not artifact_id:
            return {
                "direct_result": {
                    "tool_text": "Error: office_inspect requires either artifact_id or vault+source.",
                    "error": "缺少 artifact_id 或 source 参数",
                    "hits_count": 0,
                }
            }
        if source and ".." in source.replace("\\", "/").split("/"):
            return {"direct_result": {"tool_text": "Error: invalid source path.", "error": "无效的 source 路径", "hits_count": 0}}
        if self._office_inspect_fn is None:
            return {"direct_result": {"tool_text": "Error: office_inspect handler is not configured.", "error": "Office 检查器未配置", "hits_count": 0}}
        try:
            raw = self._office_inspect_fn(dict(args))
        except AssistantCancelled:
            raise
        except Exception as exc:
            return {"direct_result": {"tool_text": f"检查 Office 文件失败：{exc}", "error": str(exc), "hits_count": 0}}
        if not isinstance(raw, dict):
            return {"direct_result": {"tool_text": "Error: office_inspect returned invalid payload.", "error": "返回格式异常", "hits_count": 0}}
        if raw.get("error"):
            err_s = str(raw["error"])
            return {"direct_result": {"tool_text": f"检查 Office 文件出错：{err_s}", "error": err_s, "hits_count": 0}}
        return {"raw": raw}

    def _commit_office_inspect(self, prepared: dict[str, Any]) -> dict[str, Any]:
        raw = prepared["raw"]
        txt = apply_secret_scrub(json.dumps(raw, ensure_ascii=False, indent=2)[:KB_READ_LINES_MAX_CHARS])
        return {
            "tool_text": txt,
            "folded_summary": f"[office_inspect] {prepared['args'].get('artifact_id') or prepared['args'].get('source')}",
            "hits_count": 1,
            "citations": [],
            "added_tokens": estimate_tokens(txt),
        }

    def _prepare_write_tool(self, tool_name: str, args: dict[str, Any], cancel_token: CancelToken) -> dict[str, Any]:
        """Phase 1 for write tools: strictly validate parameters & vault whitelist without mutating state."""
        if cancel_token.is_cancelled:
            raise AssistantCancelled("请求已取消")
        if tool_name == "doc_draft":
            title = str(args.get("title") or "").strip()
            content = str(args.get("content") or "").strip()
            blocks = args.get("blocks")
            if not title or (not content and not isinstance(blocks, list)):
                return {"direct_result": {"tool_text": "Error: doc_draft requires title and content/blocks.", "error": "doc_draft 缺少必要参数", "hits_count": 0}}
        elif tool_name == "doc_patch":
            bid = str(args.get("block_id") or "").strip()
            op = str(args.get("op") or "").strip().lower()
            if not bid or op not in {"replace", "insert_after", "delete"}:
                return {"direct_result": {"tool_text": "Error: doc_patch requires block_id and valid op.", "error": "doc_patch 参数不合法", "hits_count": 0}}
        elif tool_name == "office_build":
            if "template_path" in args and args.get("template_path") is not None:
                return {"direct_result": {"tool_text": "Error: raw template_path is forbidden; use vault+source or template_artifact_id.", "error": "禁止裸传 template_path，请改用 vault+source 或 template_artifact_id", "hits_count": 0}}
            fmt = str(args.get("format") or "").strip().lower()
            title = str(args.get("title") or "").strip()
            if fmt not in {"docx", "xlsx", "pptx"} or not title:
                return {"direct_result": {"tool_text": "Error: office_build requires format (docx/xlsx/pptx) and title.", "error": "office_build 参数不合法", "hits_count": 0}}
            src = str(args.get("source") or "").strip()
            if src and ".." in src.replace("\\", "/").split("/"):
                return {"direct_result": {"tool_text": "Error: invalid source path.", "error": "无效的 source 路径", "hits_count": 0}}
            tpl_aid = str(args.get("template_artifact_id") or "").strip()
            if tpl_aid and (".." in tpl_aid or "/" in tpl_aid or "\\" in tpl_aid):
                return {"direct_result": {"tool_text": "Error: invalid template_artifact_id.", "error": "无效的 template_artifact_id", "hits_count": 0}}
        elif tool_name == "office_patch":
            aid = str(args.get("artifact_id") or "").strip()
            ops = args.get("operations")
            if not aid or not isinstance(ops, list) or not ops:
                return {"direct_result": {"tool_text": "Error: office_patch requires artifact_id and non-empty operations.", "error": "office_patch 参数不合法", "hits_count": 0}}
        return {"is_write": True, "validated_args": copy.deepcopy(args)}

    def _commit_write_tool(self, prepared: dict[str, Any]) -> dict[str, Any]:
        """Phase 2 for write tools: execute strictly serially on the main thread."""
        tool_name = str(prepared.get("tool") or "")
        handler = self._write_handlers.get(tool_name)
        if handler is None:
            return {
                "tool_text": f"Error: write handler for '{tool_name}' is not configured.",
                "error": f"{tool_name} 写入处理器未配置",
                "hits_count": 0,
            }
        v_args = prepared.get("validated_args") if isinstance(prepared.get("validated_args"), dict) else {}
        try:
            res = handler(v_args)
        except AssistantCancelled:
            raise
        except Exception as exc:
            return {"tool_text": f"执行 {tool_name} 失败：{exc}", "error": str(exc), "hits_count": 0}
        if not isinstance(res, dict):
            return {"tool_text": f"Error: {tool_name} returned invalid payload.", "error": "返回格式异常", "hits_count": 0}
        if res.get("error"):
            err_s = str(res["error"])
            return {"tool_text": f"执行 {tool_name} 出错：{err_s}", "error": err_s, "hits_count": 0}

        tool_txt = apply_secret_scrub(str(res.get("tool_text") or json.dumps(res, ensure_ascii=False)))
        out = dict(res)
        out["tool_text"] = tool_txt
        out.setdefault("folded_summary", f"[{tool_name}] 已完成提交")
        out.setdefault("hits_count", 1)
        out.setdefault("citations", [])
        out.setdefault("added_tokens", estimate_tokens(tool_txt))
        return out

    def _prepare_dingtalk_tool(self, tool_name: str, args: dict[str, Any], cancel_token: CancelToken) -> dict[str, Any]:
        if cancel_token.is_cancelled:
            raise AssistantCancelled("请求已取消")
        if self._dingtalk_live_fn is None:
            return {
                "direct_result": {
                    "tool_text": "Error: DingTalk live query is not enabled or not logged in.",
                    "error": "钉钉实时查询未启用或尚未登录",
                    "hits_count": 0,
                }
            }
        try:
            raw = self._dingtalk_live_fn(tool_name, args, cancel_token)
        except AssistantCancelled:
            raise
        except Exception as exc:
            err_msg = apply_secret_scrub(str(exc) or "钉钉查询失败")
            return {
                "direct_result": {
                    "tool_text": f"Error calling {tool_name}: {err_msg}",
                    "error": err_msg,
                    "hits_count": 0,
                }
            }
        items = raw.get("items") if isinstance(raw, dict) and isinstance(raw.get("items"), list) else []
        summary_text = apply_secret_scrub(str((raw or {}).get("text") or "").strip())
        if len(summary_text) > KB_READ_LINES_MAX_CHARS:
            summary_text = summary_text[:KB_READ_LINES_MAX_CHARS]
        return {
            "dt_tool": tool_name,
            "dt_items": items[:12],
            "dt_text": summary_text,
            "dt_label": self._dingtalk_profile_label or "钉钉实时",
        }

    def _commit_dingtalk_tool(self, prepared: dict[str, Any]) -> dict[str, Any]:
        label = str(prepared.get("dt_label") or "钉钉实时")
        dt_tool = str(prepared.get("dt_tool") or "dingtalk")
        items = prepared.get("dt_items") or []
        summary_text = str(prepared.get("dt_text") or "").strip()

        rendered_parts: list[str] = []
        used_chars = 0
        hits_count = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            src = apply_secret_scrub(str(item.get("source") or f"dingtalk://{dt_tool}").strip())
            hd = apply_secret_scrub(str(item.get("heading") or dt_tool).strip())
            snip = apply_secret_scrub(str(item.get("snippet") or item.get("text") or "").strip())
            ext_url = str(item.get("external_url") or "").strip()
            if not snip:
                continue
            remain = KB_READ_LINES_MAX_CHARS - used_chars
            if remain <= 80:
                break
            snip_clipped = snip[: max(80, remain - 80)]
            entry, _ = self.pool.add_dingtalk_result(
                vault_id="__dingtalk_live__",
                vault_name=label,
                source=src,
                heading=hd,
                snippet=snip_clipped,
                external_url=ext_url,
            )
            block = format_evidence_entry(entry, snip_clipped)
            if used_chars + len(block) > KB_READ_LINES_MAX_CHARS and rendered_parts:
                break
            rendered_parts.append(block)
            used_chars += len(block) + 2
            hits_count += 1

        if not rendered_parts and summary_text:
            clipped = summary_text[:KB_READ_LINES_MAX_CHARS]
            entry, _ = self.pool.add_dingtalk_result(
                vault_id="__dingtalk_live__",
                vault_name=label,
                source=f"dingtalk://{dt_tool}",
                heading=f"{label} / {dt_tool}",
                snippet=clipped,
            )
            rendered_parts.append(format_evidence_entry(entry, clipped))
            hits_count = 1

        tool_text = "\n\n".join(rendered_parts)[:KB_READ_LINES_MAX_CHARS]
        if not tool_text:
            tool_text = f"（{label} 未检索到匹配结果）"
        return {
            "tool_text": tool_text,
            "hits_count": hits_count,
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
