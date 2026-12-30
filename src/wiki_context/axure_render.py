"""Zero-dependency visual IR extractor and SVG/HTML renderer for Axure RP (`.rp`) files.

Converts Axure RP 9/10/11 binary `.rp` prototypes (and legacy RP 7/8 ZIP files via
wireframe fallback) into:
1. A structured Visual IR dictionary (styles, geometry, cubic Bezier control points,
   deduplicated embedded images, multi-state DynamicPanels, rich text runs, annotations,
   and click interaction hotspots).
2. Per-page self-contained pure SVG 1.1 strings (strict XML escaping, zero `<script>`,
   zero `<foreignObject>`, base64 `data:` URIs inside `<image>` tags).
3. Single-file offline interactive HTML5 prototypes (Sitemap tree, zoom/fit, DynamicPanel
   state switching, hotspot navigation with history, annotations drawer, SVG download).
"""

from __future__ import annotations

import base64
import hashlib
import html as _html
import json
import math
import re
import struct
import subprocess
import tempfile
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as _xml_escape, quoteattr as _xml_quoteattr

from .axure_rp import (
    MAX_DIAGRAM_DEPTH,
    MAX_RP_PARTS,
    _BDOM_MAGIC,
    _XML_VERSION_RE,
    _clean_str,
    _collect_annotations,
    _extract_richtext,
    _open_rp_container,
    _pairs_to_dict,
    _parse_bdom,
    _read_rp_part,
    _walk_tree_map,
)
from .state_lock import atomic_write_text, resolve_external_tool

_PT_TO_PX = 4.0 / 3.0
_MAX_IMAGE_BYTES = 24 * 1024 * 1024  # 24 MiB safety guard per single embedded image
_DEFAULT_FONT_STACK = (
    '-apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", '
    '"Microsoft YaHei", "Segoe UI", Arial, sans-serif'
)
_ALLOWED_IMAGE_MIMES = frozenset({
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/svg+xml",
    "image/bmp",
})
_SAFE_URL_RE = re.compile(r"^(https?://|mailto:)", re.IGNORECASE)
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")
_ASSET_TOKEN_PREFIX = "__WCTX_RP_ASSET_"
_ASSET_TOKEN_SUFFIX = "__"
_DP_SLOT_RE_TMPL = '<g data-dp-slot="{slot_id}"></g>'


# ---------------------------------------------------------------------------
# Low-level decoding helpers
# ---------------------------------------------------------------------------

def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
        return default if (math.isnan(f) or math.isinf(f)) else f
    except (TypeError, ValueError):
        return default


def _is_finite(val: Any) -> bool:
    try:
        f = float(val)
        return not (math.isnan(f) or math.isinf(f))
    except (TypeError, ValueError):
        return False


def _fmt_num(val: float) -> str:
    if abs(val) < 1e-6:
        return "0"
    if abs(val - round(val)) < 1e-3:
        return str(int(round(val)))
    return f"{val:.2f}".rstrip("0").rstrip(".")


def _sanitize_id(raw: str, prefix: str = "id") -> str:
    cleaned = _SAFE_ID_RE.sub("_", str(raw or "")).strip("_")
    return f"{prefix}_{cleaned}" if cleaned else prefix


def _argb_to_svg(val: Any) -> tuple[str, float] | None:
    """Decode signed/unsigned 32-bit ARGB int into ``("#rrggbb", alpha_0_1)`` or ``None`` if transparent."""
    if not isinstance(val, int) or isinstance(val, bool):
        return None
    u = val & 0xFFFFFFFF
    a = (u >> 24) & 0xFF
    if a == 0:
        return None
    r = (u >> 16) & 0xFF
    g = (u >> 8) & 0xFF
    b = u & 0xFF
    return f"#{r:02x}{g:02x}{b:02x}", round(a / 255.0, 4)


def _decode_fill(val: Any) -> dict[str, Any] | None:
    """Decode Axure fill structure (solid ARGB or linear-gradient)."""
    if isinstance(val, int) and not isinstance(val, bool):
        c = _argb_to_svg(val)
        return {"type": "solid", "color": c[0], "opacity": c[1]} if c else {"type": "none"}
    if not isinstance(val, list):
        return None
    d = _pairs_to_dict(val)
    ftype = str(d.get("fill-type") or "").strip().lower()
    if ftype == "none":
        return {"type": "none"}
    if ftype == "solid":
        c = _argb_to_svg(d.get("fill-color"))
        return {"type": "solid", "color": c[0], "opacity": c[1]} if c else {"type": "none"}
    if ftype in {"linear-gradient", "gradient"}:
        colors_raw = d.get("fill-colors") or []
        offsets_raw = d.get("fill-offsets") or []
        stops: list[dict[str, Any]] = []
        for idx, raw_c in enumerate(colors_raw):
            c = _argb_to_svg(raw_c)
            if c is None:
                c = ("#000000", 0.0)
            off = _safe_float(offsets_raw[idx], idx / max(1, len(colors_raw) - 1)) if idx < len(offsets_raw) else (
                idx / max(1, len(colors_raw) - 1)
            )
            stops.append({
                "offset": max(0.0, min(1.0, off)),
                "color": c[0],
                "opacity": c[1],
            })
        if not stops:
            return {"type": "none"}
        cp = _pairs_to_dict(d.get("fill-center-point"))
        ax = _pairs_to_dict(d.get("fill-axis1"))
        if "X" in cp and "Y" in cp and "X" in ax and "Y" in ax:
            x1 = _safe_float(cp.get("X"), 0.5)
            y1 = _safe_float(cp.get("Y"), 0.0)
            x2 = _safe_float(ax.get("X"), 0.5)
            y2 = _safe_float(ax.get("Y"), 1.0)
        else:
            ang = math.radians(_safe_float(d.get("fill-angle"), 0.0))
            dx = math.sin(ang) * 0.5
            dy = -math.cos(ang) * 0.5
            x1, y1, x2, y2 = 0.5 - dx, 0.5 - dy, 0.5 + dx, 0.5 + dy
        return {
            "type": "linear-gradient",
            "x1": x1,
            "y1": y1,
            "x2": x2,
            "y2": y2,
            "stops": stops,
        }
    return None


def _detect_image_mime(raw: bytes, ext_hint: str = "") -> str | None:
    if not raw:
        return None
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith(b"BM"):
        return "image/bmp"
    head = raw[:512].lstrip()
    low_head = head.lower()
    if low_head.startswith(b"<svg") or (low_head.startswith(b"<?xml") and b"<svg" in raw[:4096].lower()):
        return "image/svg+xml"
    ext = ext_hint.strip().lower().lstrip(".")
    ext_map = {
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "gif": "image/gif",
        "webp": "image/webp",
        "svg": "image/svg+xml",
        "bmp": "image/bmp",
    }
    return ext_map.get(ext)


def _normalize_font_family(raw: Any) -> str:
    fam = _clean_str(str(raw or "")).strip().strip('"').strip("'")
    if not fam or fam.lower() in {"applied font", "default"}:
        return _DEFAULT_FONT_STACK
    safe_fam = fam.replace('"', "").replace("'", "").replace(";", "").replace("<", "").replace(">", "")
    return f'"{safe_fam}", {_DEFAULT_FONT_STACK}'


def _parse_single_proplist(
    prop_list: Any,
    *,
    register_asset: Any | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Parse a `PropList` into three precedence buckets: ``(tier_40, tier_80, tier_c0)``."""
    b40: dict[str, Any] = {}
    b80: dict[str, Any] = {}
    bc0: dict[str, Any] = {}
    if not isinstance(prop_list, list):
        return b40, b80, bc0

    for item in prop_list:
        pd = _pairs_to_dict(item)
        dn = pd.get("DOAName")
        val = pd.get("Value")
        if not isinstance(dn, int):
            continue
        hi = dn & 0xC0000000
        lo = dn & 0xFFFF
        bucket = bc0 if hi == 0xC0000000 else (b80 if hi == 0x80000000 else b40)

        if lo == 0x0000 and isinstance(val, str) and val:
            bucket["base_style_id"] = val
        elif lo == 0x0001 and isinstance(val, str):
            bucket["font_family"] = val
        elif lo == 0x0002:
            fs = _safe_float(val, 0.0)
            if fs > 0:
                bucket["font_size_px"] = fs * _PT_TO_PX
        elif lo == 0x0003:
            if isinstance(val, bool):
                bucket["bold"] = val
            elif isinstance(val, int):
                bucket["bold"] = val != 0
        elif lo == 0x03E9:
            try:
                bucket["font_weight"] = int(val)
            except (TypeError, ValueError):
                pass
        elif lo == 0x0004:
            bucket["italic"] = bool(val) if not isinstance(val, int) else (val != 0)
        elif lo == 0x0005:
            bucket["underline"] = bool(val) if not isinstance(val, int) else (val != 0)
        elif lo == 0x0006:
            fc = _decode_fill(val)
            if fc and fc.get("type") == "solid":
                bucket["fore_color"] = fc["color"]
                bucket["fore_opacity"] = fc["opacity"]
            elif fc and fc.get("type") == "none":
                bucket["fore_color"] = None
        elif lo == 0x0007:
            fl = _decode_fill(val)
            if fl is not None:
                bucket["fill"] = fl
        elif lo == 0x0008:
            bc = _decode_fill(val)
            if bc and bc.get("type") == "solid":
                bucket["border_color"] = bc["color"]
                bucket["border_opacity"] = bc["opacity"]
            elif bc and bc.get("type") == "none":
                bucket["border_color"] = None
        elif lo == 0x0009:
            try:
                bucket["h_align"] = int(val)
            except (TypeError, ValueError):
                pass
        elif lo == 0x000A:
            try:
                bucket["v_align"] = int(val)
            except (TypeError, ValueError):
                pass
        elif lo == 0x000B:
            bucket["pad_left"] = max(0.0, _safe_float(val, 0.0))
        elif lo == 0x000C:
            bucket["pad_top"] = max(0.0, _safe_float(val, 0.0))
        elif lo == 0x000D:
            bucket["pad_right"] = max(0.0, _safe_float(val, 0.0))
        elif lo == 0x000E:
            bucket["pad_bottom"] = max(0.0, _safe_float(val, 0.0))
        elif lo == 0x000F:
            bucket["border_width"] = max(0.0, _safe_float(val, 0.0))
        elif lo == 0x0010:
            try:
                bucket["line_pattern"] = int(val)
            except (TypeError, ValueError):
                pass
        elif lo == 0x0011 and isinstance(val, list):
            ld = _pairs_to_dict(val)
            try:
                bucket["arrow_start"] = int(ld.get("Start", 1))
                bucket["arrow_end"] = int(ld.get("End", 1))
            except (TypeError, ValueError):
                pass
        elif lo == 0x0014:
            ls = _safe_float(val, 0.0)
            if ls > 0:
                bucket["line_spacing_px"] = ls * _PT_TO_PX
        elif lo == 0x001B and isinstance(val, list):
            vd = _pairs_to_dict(val)
            st = vd.get("Stream")
            ext_hint = str(vd.get("Extension") or "")
            img_hash = str(vd.get("Hash") or "").strip()
            if isinstance(st, tuple) and len(st) == 2 and st[0] == "$bytes" and isinstance(st[1], (bytes, bytearray)):
                raw_bytes = bytes(st[1])
                if 0 < len(raw_bytes) <= _MAX_IMAGE_BYTES and register_asset is not None:
                    aid = register_asset(raw_bytes, ext_hint, img_hash)
                    if aid:
                        bucket["image_id"] = aid
        elif lo == 0x0022 and isinstance(val, list):
            # Page/widget background alignment hints
            pass
        elif lo == 0x0032:
            bucket["rotation"] = _safe_float(val, 0.0)
        elif lo == 0x0046:
            bucket["opacity"] = max(0.0, min(1.0, _safe_float(val, 1.0)))
        elif lo == 0x0047:
            bucket["corner_radius"] = max(0.0, _safe_float(val, 0.0))
        elif lo == 0x0048 and isinstance(val, list):
            sd = _pairs_to_dict(val)
            if sd.get("On"):
                sc = _argb_to_svg(sd.get("Color"))
                if sc:
                    bucket["outer_shadow"] = {
                        "dx": _safe_float(sd.get("OffsetX"), 0.0),
                        "dy": _safe_float(sd.get("OffsetY"), 0.0),
                        "blur": max(0.0, _safe_float(sd.get("BlurRadius"), 0.0)),
                        "color": sc[0],
                        "opacity": sc[1],
                    }
            else:
                bucket["outer_shadow"] = None
        elif lo == 0x0050:
            try:
                bucket["corner_mask"] = int(val)
            except (TypeError, ValueError):
                pass
        elif lo == 0x0051:
            try:
                bucket["border_mask"] = int(val)
            except (TypeError, ValueError):
                pass
        elif lo == 0x0065 and isinstance(val, list):
            vd = _pairs_to_dict(val)
            if "X" in vd and "Y" in vd:
                bucket["x"] = _safe_float(vd.get("X"), 0.0)
                bucket["y"] = _safe_float(vd.get("Y"), 0.0)
        elif lo == 0x0069 and isinstance(val, list):
            vd = _pairs_to_dict(val)
            if "Width" in vd and "Height" in vd:
                bucket["w"] = max(0.0, _safe_float(vd.get("Width"), 0.0))
                bucket["h"] = max(0.0, _safe_float(vd.get("Height"), 0.0))

    return b40, b80, bc0


def _merge_style_dict(base_styles: dict[str, dict[str, Any]], b40: dict[str, Any], b80: dict[str, Any], bc0: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "x": 0.0,
        "y": 0.0,
        "w": 0.0,
        "h": 0.0,
        "font_family": "Applied Font",
        "font_size_px": 13.0,
        "font_weight": 400,
        "bold": False,
        "italic": False,
        "underline": False,
        "fore_color": "#333333",
        "fore_opacity": 1.0,
        "fill": {"type": "none"},
        "border_color": None,
        "border_opacity": 1.0,
        "border_width": 0.0,
        "line_pattern": 1,
        "arrow_start": 1,
        "arrow_end": 1,
        "h_align": 1,
        "v_align": 1,
        "pad_left": 2.0,
        "pad_top": 2.0,
        "pad_right": 2.0,
        "pad_bottom": 2.0,
        "line_spacing_px": 0.0,
        "rotation": 0.0,
        "opacity": 1.0,
        "corner_radius": 0.0,
        "corner_mask": 15,
        "border_mask": 15,
        "outer_shadow": None,
        "image_id": None,
    }
    base_id = bc0.get("base_style_id") or b80.get("base_style_id") or b40.get("base_style_id")
    if base_id and base_id in base_styles:
        out.update(base_styles[base_id])
    out.update(b40)
    out.update(b80)
    out.update(bc0)
    if out.get("bold") and int(out.get("font_weight") or 400) < 600:
        out["font_weight"] = 700
    return out


def _extract_rich_paragraphs(
    obj: dict[str, Any],
    style: dict[str, Any],
) -> list[dict[str, Any]]:
    """Extract styled paragraphs & runs from a widget's RichTextBlock or plain Text."""
    default_font = str(style.get("font_family") or "Applied Font")
    default_size = _safe_float(style.get("font_size_px"), 13.0) or 13.0
    default_weight = int(style.get("font_weight") or (700 if style.get("bold") else 400))
    default_italic = bool(style.get("italic"))
    default_underline = bool(style.get("underline"))
    default_color = style.get("fore_color") or "#333333"
    default_opacity = _safe_float(style.get("fore_opacity"), 1.0)
    default_halign = int(style.get("h_align") if style.get("h_align") is not None else 1)
    default_ls = _safe_float(style.get("line_spacing_px"), 0.0)

    rtb = obj.get("RichTextBlock")
    if isinstance(rtb, list):
        d = _pairs_to_dict(rtb)
        attr = _pairs_to_dict(d.get("attributed-string")) or d
        raw_paras = attr.get("Paragraphs") or []
        if raw_paras:
            out_paras: list[dict[str, Any]] = []
            for p in raw_paras:
                pd = _pairs_to_dict(p)
                halign = int(pd["HorizontalAlignment"]) if isinstance(pd.get("HorizontalAlignment"), int) else default_halign
                ls_pt = _safe_float(pd.get("LineSpacing"), 0.0)
                ls_px = (ls_pt * _PT_TO_PX) if ls_pt > 0 else default_ls
                runs: list[dict[str, Any]] = []
                for inl in pd.get("Inlines") or []:
                    idict = _pairs_to_dict(inl)
                    raw_txt = idict.get("Text")
                    if not isinstance(raw_txt, str) or not raw_txt:
                        continue
                    txt = _clean_str(raw_txt).replace("\u2028", "\n").replace("\u2029", "\n")
                    r_fam = str(idict.get("Family") or default_font)
                    r_sz_pt = _safe_float(idict.get("Size"), 0.0)
                    r_sz_px = (r_sz_pt * _PT_TO_PX) if r_sz_pt > 0 else default_size
                    r_wt = int(idict.get("Weight")) if isinstance(idict.get("Weight"), int) else default_weight
                    r_style_flag = idict.get("Style")
                    r_it = (int(r_style_flag) != 0) if isinstance(r_style_flag, int) else default_italic
                    r_ul = bool(idict.get("Underline")) if "Underline" in idict else default_underline
                    r_st = bool(idict.get("Strikethrough"))
                    r_col_tuple = _argb_to_svg(idict.get("Color"))
                    if r_col_tuple is not None:
                        r_col, r_op = r_col_tuple
                    else:
                        r_col, r_op = default_color, default_opacity
                    runs.append({
                        "text": txt,
                        "family": r_fam,
                        "size": round(r_sz_px, 2),
                        "weight": r_wt,
                        "italic": r_it,
                        "underline": r_ul,
                        "strike": r_st,
                        "color": r_col,
                        "opacity": r_op,
                    })
                if runs:
                    out_paras.append({"h_align": halign, "line_spacing": round(ls_px, 2), "runs": runs})
            if out_paras:
                return out_paras

    fallback = ""
    if isinstance(obj.get("Text"), str):
        fallback = _clean_str(obj["Text"])
    elif isinstance(obj.get("PlaceholderText"), str):
        fallback = _clean_str(obj["PlaceholderText"])
    if not fallback.strip():
        return []
    out_fb: list[dict[str, Any]] = []
    for line in fallback.splitlines():
        out_fb.append({
            "h_align": default_halign,
            "line_spacing": round(default_ls, 2),
            "runs": [{
                "text": line,
                "family": default_font,
                "size": round(default_size, 2),
                "weight": default_weight,
                "italic": default_italic,
                "underline": default_underline,
                "strike": False,
                "color": default_color,
                "opacity": default_opacity,
            }],
        })
    return out_fb


def _extract_control_points(obj: dict[str, Any]) -> tuple[list[list[dict[str, Any]]], bool] | None:
    """Parse normalized cubic Bezier `ControlPoints` subpaths and closure flag."""
    raw_cps = obj.get("ControlPoints")
    if not isinstance(raw_cps, list) or not raw_cps:
        return None
    subpaths: list[list[dict[str, Any]]] = []
    all_closed = True
    for sp in raw_cps:
        if not isinstance(sp, list) or len(sp) < 2:
            continue
        pts: list[dict[str, Any]] = []
        for pt_raw in sp:
            pd = _pairs_to_dict(pt_raw)
            p_xy = _pairs_to_dict(pd.get("Path"))
            if not (_is_finite(p_xy.get("X")) and _is_finite(p_xy.get("Y"))):
                continue
            lh = _pairs_to_dict(pd.get("LowerHandle"))
            hh = _pairs_to_dict(pd.get("HigherHandle"))
            pts.append({
                "x": float(p_xy["X"]),
                "y": float(p_xy["Y"]),
                "lx": float(lh["X"]) if _is_finite(lh.get("X")) else None,
                "ly": float(lh["Y"]) if _is_finite(lh.get("Y")) else None,
                "hx": float(hh["X"]) if _is_finite(hh.get("X")) else None,
                "hy": float(hh["Y"]) if _is_finite(hh.get("Y")) else None,
                "seg": bool(pd.get("HigherSegmentExists", True)),
            })
        if len(pts) >= 2:
            if not pts[-1]["seg"]:
                all_closed = False
            subpaths.append(pts)
    if not subpaths:
        return None
    return subpaths, all_closed


def _extract_widget_interactions(
    obj: dict[str, Any],
    objs: dict[str, dict[str, Any]],
    pkg_id_to_page_idx: dict[str, int],
    pkg_names: dict[str, str],
) -> list[dict[str, Any]]:
    """Extract click links and panel-state actions owned by one widget's `InteractionMap`."""
    imap_ref = obj.get("InteractionMap")
    if not (isinstance(imap_ref, tuple) and len(imap_ref) == 2 and imap_ref[0] == "$ref"):
        return []
    imap = objs.get(imap_ref[1]) or {}
    nt: dict[str, Any] = {}
    for entry in imap.get("node-table") or []:
        if isinstance(entry, tuple) and len(entry) == 2 and isinstance(entry[0], tuple):
            nt[str(entry[0][1])] = entry[1]
    tree_ref = imap.get("tree")
    if not (isinstance(tree_ref, tuple) and len(tree_ref) == 2 and tree_ref[0] == "$ref"):
        return []
    tree = objs.get(tree_ref[1]) or {}

    actions: list[dict[str, Any]] = []
    visited: set[str] = set()

    def _walk(nid: str, in_click: bool, depth: int) -> None:
        if not nid or nid in visited or depth > 12:
            return
        visited.add(nid)
        val = nt.get(nid)
        node_obj = objs.get(val[1]) if (isinstance(val, tuple) and len(val) == 2 and val[0] == "$ref") else None
        cur_click = in_click
        if node_obj:
            ntype = node_obj.get("$type", "")
            if ntype == "Axure:InteractionEvent":
                ev = node_obj.get("event-type")
                # 16 = OnClick in Axure RP 9/10/11
                cur_click = (ev == 16)
            elif ntype == "Axure:InteractionLinkWindowAction" and cur_click:
                tref = node_obj.get("target")
                target = objs.get(tref[1]) if (isinstance(tref, tuple) and len(tref) == 2 and tref[0] == "$ref") else {}
                tpid = target.get("target-page-id")
                if isinstance(tpid, tuple) and len(tpid) == 2 and isinstance(tpid[1], str):
                    pg_guid = tpid[1]
                    pg_idx = pkg_id_to_page_idx.get(pg_guid)
                    pg_name = pkg_names.get(pg_guid, "").strip()
                    if pg_idx is not None:
                        actions.append({
                            "kind": "page",
                            "target_page_id": pg_guid,
                            "target_page_idx": pg_idx,
                            "label": pg_name,
                        })
                else:
                    lref = target.get("target-literal")
                    lit = objs.get(lref[1]) if (isinstance(lref, tuple) and len(lref) == 2 and lref[0] == "$ref") else {}
                    raw_url = str(lit.get("value") or "").strip() if lit.get("$type") == "Axure:Expr:StringLiteral" else ""
                    if raw_url and _SAFE_URL_RE.match(raw_url):
                        actions.append({
                            "kind": "url",
                            "url": raw_url,
                            "label": raw_url,
                        })
            elif ntype == "Axure:InteractionSetPanelStateAction" and cur_click:
                # Record descriptor for UI hint (best effort)
                actions.append({"kind": "set_panel_state"})

        node_rec = objs.get(nid) or {}
        for ch_ref in node_rec.get("children") or []:
            if isinstance(ch_ref, tuple) and len(ch_ref) == 2 and ch_ref[0] == "$ref":
                _walk(str(ch_ref[1]), cur_click, depth + 1)

    for ch_ref in tree.get("children") or []:
        if isinstance(ch_ref, tuple) and len(ch_ref) == 2 and ch_ref[0] == "$ref":
            _walk(str(ch_ref[1]), False, 0)
    return actions


def _widget_plain_text(paras: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for p in paras:
        s = "".join(str(r.get("text") or "") for r in (p.get("runs") or [])).strip()
        if s:
            lines.append(s)
    return " ".join(lines)


# ---------------------------------------------------------------------------
# Visual IR extraction
# ---------------------------------------------------------------------------

def _index_manifest_nodes(root_node: dict[str, Any]) -> tuple[dict[str, int], dict[str, int]]:
    pkg_offsets: dict[str, int] = {}
    thumb_offsets: dict[str, int] = {}

    def _walk(node: dict[str, Any], cid: str | None = None) -> None:
        if len(pkg_offsets) >= MAX_RP_PARTS:
            return
        parts = node.get("parts") or {}
        if cid:
            if isinstance(parts.get("package"), int):
                pkg_offsets[cid] = int(parts["package"])
            if isinstance(parts.get("thumbnail"), int):
                thumb_offsets[cid] = int(parts["thumbnail"])
        for ch_id, ch_node in (node.get("children") or {}).items():
            if isinstance(ch_node, dict):
                _walk(ch_node, str(ch_id))

    _walk(root_node)
    return pkg_offsets, thumb_offsets


def _parse_design_document(
    data: bytes,
    base: int,
    root_node: dict[str, Any],
    pkg_offsets: dict[str, int],
) -> dict[str, Any]:
    root_parts = root_node.get("parts") or {}
    axure_version = ""
    for pname, off in root_parts.items():
        if str(pname).endswith(".version") and isinstance(off, int):
            if not axure_version:
                axure_version = str(pname).removesuffix(".version")
            try:
                _, vraw = _read_rp_part(data, base, off)
                m = _XML_VERSION_RE.search(vraw.decode("utf-8", errors="replace"))
                if m and not axure_version:
                    axure_version = m.group(1)
            except (ValueError, OSError, struct.error):
                pass

    dd_off = root_parts.get("DesignDocument")
    if not isinstance(dd_off, int):
        raise ValueError("Missing DesignDocument part in .rp manifest")

    _, dd_raw = _read_rp_part(data, base, dd_off)
    dd_rg, dd_objs = _parse_bdom(dd_raw, keep_bytes=False)
    doc = dd_objs.get(dd_rg or "") or {}

    base_styles: dict[str, dict[str, Any]] = {}
    style_aliases: dict[str, str] = {}
    for o in dd_objs.values():
        if o.get("$type") == "Axure:StyleSheet":
            for pair in o.get("GuidToDuplicate") or []:
                if isinstance(pair, tuple) and len(pair) == 2 and isinstance(pair[0], str) and isinstance(pair[1], str):
                    style_aliases[pair[0]] = pair[1]
        elif o.get("$type") == "Axure:Style":
            sid = str(o.get("Id") or o.get("$id") or "")
            if not sid:
                continue
            b40, b80, bc0 = _parse_single_proplist(o.get("PropList"), register_asset=None)
            merged: dict[str, Any] = {}
            merged.update(b40)
            merged.update(b80)
            merged.update(bc0)
            merged.pop("x", None)
            merged.pop("y", None)
            merged.pop("w", None)
            merged.pop("h", None)
            base_styles[sid] = merged

    def _resolve_style_chain(sid: str | None, seen: set[str] | None = None) -> dict[str, Any]:
        if not sid:
            return {}
        vis = seen if seen is not None else set()
        cur = sid
        if cur not in base_styles and cur in style_aliases:
            cur = style_aliases[cur]
        if cur in vis or cur not in base_styles:
            return {}
        vis.add(cur)
        st = base_styles[cur]
        parent = _resolve_style_chain(st.get("base_style_id"), vis)
        out = dict(parent)
        out.update(st)
        return out

    resolved_base_styles = {sid: _resolve_style_chain(sid) for sid in base_styles}
    for dup_id, canon_id in style_aliases.items():
        if dup_id not in resolved_base_styles and canon_id in resolved_base_styles:
            resolved_base_styles[dup_id] = dict(resolved_base_styles[canon_id])

    page_base_styles: dict[str, dict[str, Any]] = {}
    for o in dd_objs.values():
        if o.get("$type") == "Axure:PageStyle":
            sid = str(o.get("Id") or o.get("$id") or "")
            if not sid:
                continue
            b40, b80, bc0 = _parse_single_proplist(o.get("PropList"), register_asset=None)
            merged = {}
            merged.update(b40)
            merged.update(b80)
            merged.update(bc0)
            page_base_styles[sid] = merged

    pkg_names: dict[str, str] = {}
    pkg_types: dict[str, str] = {}
    for ref in doc.get("PackageInfos") or []:
        if not (isinstance(ref, tuple) and len(ref) == 2 and ref[0] == "$ref"):
            continue
        info = dd_objs.get(ref[1]) or {}
        pid_pair = info.get("package-id")
        if isinstance(pid_pair, tuple) and len(pid_pair) == 2:
            ptype_s, pguid = str(pid_pair[0]), str(pid_pair[1])
            pkg_types[pguid] = ptype_s
            pkg_names[pguid] = _clean_str(str(info.get("package-name") or "")).strip()

    ordered_pages, _ = _walk_tree_map(dd_objs, doc.get("sitemap"), pkg_names)
    seen_pages = {pid for pid, _ in ordered_pages}
    for pguid, ptype_s in pkg_types.items():
        if ptype_s == "Axure:Page" and pguid not in seen_pages and pguid in pkg_offsets:
            name = pkg_names.get(pguid, "") or pguid[:8]
            ordered_pages.append((pguid, [name]))

    pkg_id_to_page_idx = {pid: i for i, (pid, _tr) in enumerate(ordered_pages)}
    sitemap_tree = _build_sitemap_tree(dd_objs, doc.get("sitemap"), pkg_names, pkg_id_to_page_idx, seen_pages, ordered_pages)

    return {
        "axure_version": axure_version,
        "base_styles": resolved_base_styles,
        "style_aliases": style_aliases,
        "page_base_styles": page_base_styles,
        "pkg_names": pkg_names,
        "pkg_types": pkg_types,
        "ordered_pages": ordered_pages,
        "pkg_id_to_page_idx": pkg_id_to_page_idx,
        "sitemap_tree": sitemap_tree,
    }


def _build_sitemap_tree(
    dd_objs: dict[str, dict[str, Any]],
    map_ref: Any,
    pkg_names: dict[str, str],
    pkg_id_to_page_idx: dict[str, int],
    seen_in_tree: set[str],
    ordered_pages: list[tuple[str, list[str]]],
) -> list[dict[str, Any]]:
    tree_nodes: list[dict[str, Any]] = []
    if isinstance(map_ref, tuple) and len(map_ref) == 2 and map_ref[0] == "$ref":
        tmap = dd_objs.get(map_ref[1]) or {}
        node_to_pkg: dict[str, str] = {}
        for entry in tmap.get("node-table") or []:
            if (
                isinstance(entry, tuple)
                and len(entry) == 2
                and isinstance(entry[0], tuple)
                and isinstance(entry[1], tuple)
                and len(entry[0]) == 2
                and len(entry[1]) == 2
            ):
                node_to_pkg[str(entry[0][1])] = str(entry[1][1])
        tree_ref = tmap.get("tree")
        tree = dd_objs.get(tree_ref[1]) if (isinstance(tree_ref, tuple) and len(tree_ref) == 2 and tree_ref[0] == "$ref") else {}
        visited: set[str] = set()

        def _visit(nid: str, depth: int) -> dict[str, Any] | None:
            if not nid or nid in visited or depth > MAX_DIAGRAM_DEPTH:
                return None
            visited.add(nid)
            node = dd_objs.get(nid) or {}
            pid = node_to_pkg.get(nid, "")
            children: list[dict[str, Any]] = []
            for ch_ref in node.get("children") or []:
                if isinstance(ch_ref, tuple) and len(ch_ref) == 2 and ch_ref[0] == "$ref":
                    child = _visit(str(ch_ref[1]), depth + 1)
                    if child is not None:
                        children.append(child)
            if not pid:
                if not children:
                    return None
                return {"page_id": "", "page_idx": None, "title": "文件夹", "children": children}
            return {
                "page_id": pid,
                "page_idx": pkg_id_to_page_idx.get(pid),
                "title": pkg_names.get(pid, "").strip() or pid[:8],
                "children": children,
            }

        for ch_ref in (tree or {}).get("children") or []:
            if isinstance(ch_ref, tuple) and len(ch_ref) == 2 and ch_ref[0] == "$ref":
                item = _visit(str(ch_ref[1]), 0)
                if item is not None:
                    tree_nodes.append(item)

    for idx, (pid, trail) in enumerate(ordered_pages):
        if pid not in seen_in_tree:
            tree_nodes.append({
                "page_id": pid,
                "page_idx": idx,
                "title": trail[-1] if trail else pid[:8],
                "children": [],
            })
    return tree_nodes


def _compute_widgets_bounds(widgets: list[dict[str, Any]]) -> tuple[float, float, float, float]:
    min_x = float("inf")
    min_y = float("inf")
    max_x = float("-inf")
    max_y = float("-inf")

    for w in widgets:
        if w.get("hidden"):
            continue
        x = _safe_float(w.get("x"), 0.0)
        y = _safe_float(w.get("y"), 0.0)
        ww = max(0.0, _safe_float(w.get("w"), 0.0))
        hh = max(0.0, _safe_float(w.get("h"), 0.0))
        # Ignore truly degenerate zero-size points with no stroke or text
        if ww <= 0 and hh <= 0 and not w.get("paragraphs"):
            continue
        if w.get("type") == "line" or (w.get("shape") in (29, 30)):
            pad = max(2.0, _safe_float((w.get("style") or {}).get("border_width"), 1.0))
            min_x = min(min_x, x - pad)
            min_y = min(min_y, y - pad)
            max_x = max(max_x, x + ww + pad)
            max_y = max(max_y, y + hh + pad)
        else:
            min_x = min(min_x, x)
            min_y = min(min_y, y)
            max_x = max(max_x, x + ww)
            max_y = max(max_y, y + hh)

    if math.isinf(min_x) or math.isinf(max_x):
        return 0.0, 0.0, 800.0, 600.0
    # Anchor at (0, 0) when content starts near origin so Axure canvas margins match
    vx = 0.0 if (0.0 <= min_x <= 240.0) else math.floor(min_x - 16.0)
    vy = 0.0 if (0.0 <= min_y <= 240.0) else math.floor(min_y - 16.0)
    vw = max(200.0, math.ceil(max_x - vx))
    vh = max(160.0, math.ceil(max_y - vy))
    # Cap runaway corrupted coordinates while preserving large dashboards (e.g. 3840x2160)
    return vx, vy, min(vw, 12000.0), min(vh, 20000.0)


def _extract_single_page(
    data: bytes,
    base: int,
    pkg_offsets: dict[str, int],
    dd_info: dict[str, Any],
    page_idx: int,
    page_guid: str,
    trail: list[str],
    assets: dict[str, dict[str, Any]],
    asset_key_to_id: dict[str, str],
    *,
    include_images: bool,
    warnings: list[str],
) -> dict[str, Any]:
    base_styles = dict(dd_info["base_styles"])
    style_aliases = dd_info.get("style_aliases") or {}
    page_base_styles = dd_info["page_base_styles"]
    pkg_names = dd_info["pkg_names"]
    pkg_id_to_page_idx = dd_info["pkg_id_to_page_idx"]

    def _register_asset(raw_bytes: bytes, ext_hint: str, img_hash: str) -> str | None:
        if not include_images:
            return None
        mime = _detect_image_mime(raw_bytes, ext_hint)
        if not mime or mime not in _ALLOWED_IMAGE_MIMES:
            return None
        dedup_key = img_hash or hashlib.sha256(raw_bytes).hexdigest()
        existing = asset_key_to_id.get(dedup_key)
        if existing:
            return existing
        aid = f"a{len(assets) + 1}_{hashlib.sha256(raw_bytes).hexdigest()[:10]}"
        asset_key_to_id[dedup_key] = aid
        assets[aid] = {
            "mime": mime,
            "b64": base64.b64encode(raw_bytes).decode("ascii"),
            "bytes": len(raw_bytes),
        }
        return aid

    poff = pkg_offsets.get(page_guid)
    if poff is None:
        return {
            "page_idx": page_idx,
            "page_id": page_guid,
            "title": trail[-1] if trail else page_guid[:8],
            "trail": list(trail),
            "bounds": {"x": 0.0, "y": 0.0, "w": 800.0, "h": 600.0},
            "bg": {"type": "solid", "color": "#ffffff", "opacity": 1.0},
            "widgets": [],
            "dynamic_panels": [],
            "annotations": [],
            "links": [],
            "link_hotspots": [],
        }

    try:
        _, praw = _read_rp_part(data, base, poff)
        if praw[:4] != _BDOM_MAGIC:
            raise ValueError("Not a BDOM package")
        prg, pobjs = _parse_bdom(praw, keep_bytes=include_images)
    except (ValueError, OSError, struct.error) as exc:
        warnings.append(f"Visual parse failed on page {page_guid[:8]}: {exc}")
        return {
            "page_idx": page_idx,
            "page_id": page_guid,
            "title": trail[-1] if trail else page_guid[:8],
            "trail": list(trail),
            "bounds": {"x": 0.0, "y": 0.0, "w": 800.0, "h": 600.0},
            "bg": {"type": "solid", "color": "#ffffff", "opacity": 1.0},
            "widgets": [],
            "dynamic_panels": [],
            "annotations": [],
            "links": [],
            "link_hotspots": [],
        }

    root_obj = pobjs.get(prg or "") or {}
    # Harvest Page.StyleCache entries (contains library widget defaults & Axure 'Default' style)
    sc_default_style: dict[str, Any] = {}
    sc_dict = _pairs_to_dict(root_obj.get("StyleCache"))
    for sc_entry in sc_dict.get("Styles") or []:
        ed = _pairs_to_dict(sc_entry)
        info = _pairs_to_dict(ed.get("Info"))
        sc_id = str(info.get("Id") or "")
        sc_name = str(info.get("Name") or "")
        sb40, sb80, sbc0 = _parse_single_proplist(ed.get("Props"), register_asset=None)
        smerged: dict[str, Any] = {}
        smerged.update(sb40)
        smerged.update(sb80)
        smerged.update(sbc0)
        smerged.pop("x", None)
        smerged.pop("y", None)
        smerged.pop("w", None)
        smerged.pop("h", None)
        if sc_name == "Default" and not sc_default_style:
            sc_default_style = dict(smerged)
        if sc_id and sc_id not in base_styles:
            base_styles[sc_id] = smerged
        elif sc_id and sc_id in base_styles:
            # Fill only missing properties from StyleCache without overriding DesignDocument StyleSheet
            merged_entry = dict(smerged)
            merged_entry.update(base_styles[sc_id])
            base_styles[sc_id] = merged_entry

    # Page background style
    page_bg: dict[str, Any] = {"type": "solid", "color": "#ffffff", "opacity": 1.0}
    ps_ref = root_obj.get("page-style")
    if isinstance(ps_ref, tuple) and len(ps_ref) == 2 and ps_ref[0] == "$ref":
        ps_obj = pobjs.get(ps_ref[1]) or {}
        pb40, pb80, pbc0 = _parse_single_proplist(ps_obj.get("PropList"), register_asset=_register_asset if include_images else None)
        merged_ps: dict[str, Any] = {}
        ps_base_id = str(ps_obj.get("Id") or "")
        if ps_base_id and ps_base_id in page_base_styles:
            merged_ps.update(page_base_styles[ps_base_id])
        merged_ps.update(pb40)
        merged_ps.update(pb80)
        merged_ps.update(pbc0)
        ps_fill = merged_ps.get("fill")
        if isinstance(ps_fill, dict) and ps_fill.get("type") in {"solid", "linear-gradient"}:
            page_bg = ps_fill
        if merged_ps.get("image_id"):
            page_bg = {"type": "solid", "color": "#ffffff", "opacity": 1.0, "image_id": merged_ps["image_id"]}

    dp_descriptors: list[dict[str, Any]] = []
    link_hotspots: list[dict[str, Any]] = []
    page_links_seen: set[tuple[str, str]] = set()
    page_links: list[dict[str, Any]] = []
    visited_states: set[str] = set()

    def _parse_diagram(
        objs: dict[str, dict[str, Any]],
        diag_ref: Any,
        origin_x: float,
        origin_y: float,
        depth: int,
    ) -> list[dict[str, Any]]:
        if depth > MAX_DIAGRAM_DEPTH or not (isinstance(diag_ref, tuple) and len(diag_ref) == 2 and diag_ref[0] == "$ref"):
            return []
        diag = objs.get(diag_ref[1]) or {}
        out_widgets: list[dict[str, Any]] = []
        visited_objs: set[str] = set()

        def _visit_refs(refs: Any, cur_depth: int, allow_layer_children: bool) -> None:
            if cur_depth > MAX_DIAGRAM_DEPTH or not isinstance(refs, list):
                return
            for ref in refs:
                if not (isinstance(ref, tuple) and len(ref) == 2 and ref[0] == "$ref"):
                    continue
                oid = ref[1]
                if not oid or oid in visited_objs:
                    continue
                o = objs.get(oid)
                if not o:
                    continue
                ot = str(o.get("$type") or "")

                if ot == "Axure:DiagramObject:Layer":
                    visited_objs.add(oid)
                    # Note: in real Axure RP 9/10/11 files, Layer children ALREADY live in
                    # diagram.diagram-objects at exact Z-order with absolute canvas coordinates.
                    # Only recurse into Layer.DiagramObjects for synthetic/fallback children not yet visited.
                    if allow_layer_children and o.get("VisibleFromSettings", True) is not False:
                        layer_children = [
                            ch for ch in (o.get("DiagramObjects") or [])
                            if isinstance(ch, tuple) and len(ch) == 2 and ch[1] not in top_level_ids
                        ]
                        if layer_children:
                            _visit_refs(layer_children, cur_depth + 1, True)
                    continue

                visited_objs.add(oid)
                if o.get("VisibleFromSettings") is False:
                    continue

                st_ref = o.get("MyStyle")
                st_obj = objs.get(st_ref[1]) if (isinstance(st_ref, tuple) and len(st_ref) == 2 and st_ref[0] == "$ref") else {}
                b40, b80, bc0 = _parse_single_proplist(
                    (st_obj or {}).get("PropList"),
                    register_asset=_register_asset if include_images else None,
                )
                # Resolve base style through GuidToDuplicate alias and MatchInfo.Id fallback
                match_info = _pairs_to_dict((st_obj or {}).get("MatchInfo"))
                raw_base_id = bc0.get("base_style_id") or b80.get("base_style_id") or b40.get("base_style_id")
                match_id = str(match_info.get("Id") or "")
                eff_base_id = raw_base_id
                if eff_base_id and eff_base_id not in base_styles and eff_base_id in style_aliases:
                    eff_base_id = style_aliases[eff_base_id]
                if (not eff_base_id or eff_base_id not in base_styles) and match_id and match_id in base_styles:
                    eff_base_id = match_id
                # Build effective style map: VectorShape inherits Axure 'Default' style beneath its named base style
                eff_bases = base_styles
                if ot == "Axure:DiagramObject:VectorShape" and sc_default_style:
                    combined = dict(sc_default_style)
                    if eff_base_id and eff_base_id in base_styles:
                        combined.update(base_styles[eff_base_id])
                    if eff_base_id:
                        eff_bases = dict(base_styles)
                        eff_bases[eff_base_id] = combined
                    else:
                        bc0 = dict(bc0)
                        b40 = dict(sc_default_style, **b40)
                if eff_base_id and eff_base_id != raw_base_id:
                    bc0 = dict(bc0)
                    bc0["base_style_id"] = eff_base_id
                style = _merge_style_dict(eff_bases, b40, b80, bc0)
                wx = _safe_float(style.get("x"), 0.0)
                wy = _safe_float(style.get("y"), 0.0)
                ww = max(0.0, _safe_float(style.get("w"), 0.0))
                wh = max(0.0, _safe_float(style.get("h"), 0.0))

                actions = _extract_widget_interactions(o, objs, pkg_id_to_page_idx, pkg_names)
                first_page_link = next((a for a in actions if a.get("kind") == "page"), None)
                first_url_link = next((a for a in actions if a.get("kind") == "url"), None)
                if first_page_link and ww > 0 and wh > 0:
                    abs_x = origin_x + wx
                    abs_y = origin_y + wy
                    key = ("page", str(first_page_link["target_page_idx"]))
                    if key not in page_links_seen:
                        page_links_seen.add(key)
                        page_links.append({
                            "kind": "page",
                            "target_page_idx": first_page_link["target_page_idx"],
                            "label": first_page_link["label"],
                        })
                    link_hotspots.append({
                        "x": round(abs_x, 2),
                        "y": round(abs_y, 2),
                        "w": round(ww, 2),
                        "h": round(wh, 2),
                        "kind": "page",
                        "target_page_idx": first_page_link["target_page_idx"],
                        "label": first_page_link["label"],
                    })
                elif first_url_link and ww > 0 and wh > 0:
                    abs_x = origin_x + wx
                    abs_y = origin_y + wy
                    key = ("url", first_url_link["url"])
                    if key not in page_links_seen:
                        page_links_seen.add(key)
                        page_links.append({
                            "kind": "url",
                            "url": first_url_link["url"],
                            "label": first_url_link["label"],
                        })
                    link_hotspots.append({
                        "x": round(abs_x, 2),
                        "y": round(abs_y, 2),
                        "w": round(ww, 2),
                        "h": round(wh, 2),
                        "kind": "url",
                        "url": first_url_link["url"],
                        "label": first_url_link["label"],
                    })

                if ot == "Axure:DiagramObject:DynamicPanel":
                    nb = _pairs_to_dict(o.get("name-block"))
                    dp_name = _clean_str(str(nb.get("text") or "")).strip() or f"面板 {len(dp_descriptors) + 1}"
                    fit_content = bool(o.get("fit-to-content", False))
                    pstate_ids = [
                        str(item[1])
                        for item in (o.get("panel-diagrams") or [])
                        if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], str)
                    ]
                    states_ir: list[dict[str, Any]] = []
                    for s_idx, sid in enumerate(pstate_ids):
                        if sid in visited_states or sid not in pkg_offsets:
                            continue
                        visited_states.add(sid)
                        try:
                            _, sraw = _read_rp_part(data, base, pkg_offsets[sid])
                            if sraw[:4] != _BDOM_MAGIC:
                                continue
                            srg, sobjs = _parse_bdom(sraw, keep_bytes=include_images)
                        except (ValueError, OSError, struct.error):
                            continue
                        sroot = sobjs.get(srg or "") or {}
                        sdiag_ref = sroot.get("diagram")
                        sdiag = sobjs.get(sdiag_ref[1]) if (isinstance(sdiag_ref, tuple) and len(sdiag_ref) == 2 and sdiag_ref[0] == "$ref") else {}
                        sname = _clean_str(str((sdiag or {}).get("Name") or "")).strip() or f"状态 {s_idx + 1}"
                        # Extract PanelDiagramStyle fill (Axure DynamicPanel state background)
                        state_bg: dict[str, Any] | None = None
                        pds_ref = (sdiag or {}).get("PanelDiagramStyle")
                        if isinstance(pds_ref, tuple) and len(pds_ref) == 2 and pds_ref[0] == "$ref":
                            pds_obj = sobjs.get(pds_ref[1]) or {}
                            db40, db80, dbc0 = _parse_single_proplist(
                                pds_obj.get("PropList"),
                                register_asset=_register_asset if include_images else None,
                            )
                            dmerged = dict(db40)
                            dmerged.update(db80)
                            dmerged.update(dbc0)
                            dfill = dmerged.get("fill")
                            if isinstance(dfill, dict) and dfill.get("type") in {"solid", "linear-gradient"}:
                                state_bg = dfill
                        swidgets = _parse_diagram(sobjs, sdiag_ref, origin_x + wx, origin_y + wy, cur_depth + 1)
                        states_ir.append({
                            "idx": len(states_ir),
                            "id": sid,
                            "name": sname,
                            "bg": state_bg,
                            "widgets": swidgets,
                        })
                    if states_ir:
                        if len(states_ir) > 1:
                            dp_descriptors.append({
                                "id": oid,
                                "name": dp_name,
                                "states": [{"idx": s["idx"], "id": s["id"], "name": s["name"]} for s in states_ir],
                            })
                        out_widgets.append({
                            "id": oid,
                            "type": "dynamic_panel",
                            "name": dp_name,
                            "x": round(wx, 2),
                            "y": round(wy, 2),
                            "w": round(ww, 2),
                            "h": round(wh, 2),
                            "opacity": _safe_float(style.get("opacity"), 1.0),
                            "clip": (not fit_content) and ww > 0 and wh > 0,
                            "states": states_ir,
                            "style": style,
                        })
                    continue

                # Determine widget kind & extract geometry/text
                paras = _extract_rich_paragraphs(o, style)
                tip = _clean_str(str(o.get("tooltip") or "")).strip()
                shape_code = int(o.get("Shape")) if isinstance(o.get("Shape"), int) else 0
                cp_data = _extract_control_points(o) if ot == "Axure:DiagramObject:VectorShape" and shape_code != 0 else None

                w_kind = "shape"
                if ot == "Axure:DiagramObject:ImageBox":
                    w_kind = "image"
                elif ot == "Axure:DiagramObject:Checkbox":
                    w_kind = "checkbox"
                elif ot == "Axure:DiagramObject:RadioButton":
                    w_kind = "radio"
                elif ot == "Axure:DiagramObject:VectorShape" and shape_code in (29, 30):
                    w_kind = "line"

                w_entry: dict[str, Any] = {
                    "id": oid,
                    "type": w_kind,
                    "shape": shape_code,
                    "x": round(wx, 2),
                    "y": round(wy, 2),
                    "w": round(ww, 2),
                    "h": round(wh, 2),
                    "style": style,
                    "paragraphs": paras,
                    "plain_text": _widget_plain_text(paras),
                    "tooltip": tip,
                    "selected": bool(o.get("Selected", False)),
                    "disabled": bool(o.get("Disabled", False)),
                    "align_right": str(o.get("align-selection-button-right") or "").lower() == "true",
                    "links": actions,
                }
                if cp_data is not None:
                    w_entry["control_points"] = cp_data[0]
                    w_entry["closed"] = cp_data[1]
                out_widgets.append(w_entry)

                # Legacy Table cells support
                cell_refs = o.get("Cells")
                if isinstance(cell_refs, list) and cell_refs:
                    _visit_refs(cell_refs, cur_depth + 1, False)

        raw_refs = diag.get("diagram-objects") or []
        top_level_ids = {
            r[1] for r in raw_refs
            if isinstance(r, tuple) and len(r) == 2 and r[0] == "$ref"
        }
        _visit_refs(raw_refs, depth, True)
        return out_widgets

    widgets = _parse_diagram(pobjs, root_obj.get("diagram"), 0.0, 0.0, 0)
    vx, vy, vw, vh = _compute_widgets_bounds(widgets)
    annotations = _collect_annotations(pobjs)

    # Convert hotspot coordinates to viewBox-normalized fractions (0..1)
    norm_hotspots: list[dict[str, Any]] = []
    for hs in link_hotspots:
        nx = (hs["x"] - vx) / vw if vw > 0 else 0.0
        ny = (hs["y"] - vy) / vh if vh > 0 else 0.0
        nw = hs["w"] / vw if vw > 0 else 0.0
        nh = hs["h"] / vh if vh > 0 else 0.0
        if nw <= 0 or nh <= 0 or nx + nw < 0 or ny + nh < 0 or nx > 1 or ny > 1:
            continue
        item = dict(hs)
        item["nx"] = round(max(0.0, nx), 6)
        item["ny"] = round(max(0.0, ny), 6)
        item["nw"] = round(min(1.0 - max(0.0, nx), nw), 6)
        item["nh"] = round(min(1.0 - max(0.0, ny), nh), 6)
        norm_hotspots.append(item)

    return {
        "page_idx": page_idx,
        "page_id": page_guid,
        "title": trail[-1] if trail else page_guid[:8],
        "trail": list(trail),
        "bounds": {"x": vx, "y": vy, "w": vw, "h": vh},
        "bg": page_bg,
        "widgets": widgets,
        "dynamic_panels": dp_descriptors,
        "annotations": annotations,
        "links": page_links,
        "link_hotspots": norm_hotspots,
    }


def _extract_zip_visual_ir(path: Path) -> dict[str, Any]:
    """Graceful wireframe Visual IR fallback for legacy Axure RP 7/8 ZIP `.rp` files."""
    from .axure_rp import _extract_zip_rp

    doc = _extract_zip_rp(path)
    pages_ir: list[dict[str, Any]] = []
    sitemap: list[dict[str, Any]] = []
    for idx, pg in enumerate(doc.pages):
        title = str(pg.get("page_label") or f"页面 {idx + 1}")
        body = "\n".join(str(b.get("content") or "") for b in (pg.get("blocks") or []) if b.get("content")).strip()
        lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
        widgets: list[dict[str, Any]] = []
        y = 32.0
        for li, line in enumerate(lines[:120]):
            is_title = li == 0
            h = 44.0 if is_title else 34.0
            widgets.append({
                "id": f"zip_{idx}_{li}",
                "type": "shape",
                "shape": 0,
                "x": 40.0,
                "y": y,
                "w": 720.0,
                "h": h,
                "style": {
                    "font_family": "Applied Font",
                    "font_size_px": 18.0 if is_title else 13.0,
                    "font_weight": 700 if is_title else 400,
                    "fore_color": "#0f172a" if is_title else "#334155",
                    "fore_opacity": 1.0,
                    "fill": {"type": "solid", "color": "#f1f5f9" if is_title else "#ffffff", "opacity": 1.0},
                    "border_color": "#cbd5e1",
                    "border_opacity": 1.0,
                    "border_width": 1.0,
                    "line_pattern": 1,
                    "h_align": 0,
                    "v_align": 1,
                    "pad_left": 12.0,
                    "pad_top": 6.0,
                    "pad_right": 12.0,
                    "pad_bottom": 6.0,
                    "corner_radius": 6.0,
                    "corner_mask": 15,
                    "border_mask": 15,
                    "opacity": 1.0,
                    "rotation": 0.0,
                },
                "paragraphs": [{
                    "h_align": 0,
                    "line_spacing": 20.0,
                    "runs": [{
                        "text": line,
                        "family": "Applied Font",
                        "size": 18.0 if is_title else 13.0,
                        "weight": 700 if is_title else 400,
                        "italic": False,
                        "underline": False,
                        "strike": False,
                        "color": "#0f172a" if is_title else "#334155",
                        "opacity": 1.0,
                    }],
                }],
                "plain_text": line,
                "tooltip": "",
                "selected": False,
                "disabled": False,
                "align_right": False,
                "links": [],
            })
            y += h + 10.0
        pages_ir.append({
            "page_idx": idx,
            "page_id": f"zip_page_{idx}",
            "title": title,
            "trail": [title],
            "bounds": {"x": 0.0, "y": 0.0, "w": 800.0, "h": max(480.0, y + 32.0)},
            "bg": {"type": "solid", "color": "#f8fafc", "opacity": 1.0},
            "widgets": widgets,
            "dynamic_panels": [],
            "annotations": [],
            "links": [],
            "link_hotspots": [],
        })
        sitemap.append({"page_id": f"zip_page_{idx}", "page_idx": idx, "title": title, "children": []})
    warnings = list(doc.warnings)
    warnings.append("旧版 ZIP 格式 .rp 仅支持文本线框还原（无原始几何坐标与样式）")
    return {
        "file_name": path.name,
        "title": path.stem,
        "container": "zip",
        "axure_version": "7/8 (ZIP)",
        "page_count": len(pages_ir),
        "sitemap": sitemap,
        "pages": pages_ir,
        "assets": {},
        "warnings": warnings,
    }


def extract_rp_visual_ir(
    path: Path | str,
    *,
    page_indices: set[int] | None = None,
    include_images: bool = True,
) -> dict[str, Any]:
    """Extract Visual IR from an Axure RP `.rp` file.

    Pass ``page_indices={0}`` to parse only selected page(s) quickly, or
    ``include_images=False`` for fast metadata/sitemap inspection.
    """
    p = Path(path)
    if zipfile.is_zipfile(p):
        ir = _extract_zip_visual_ir(p)
        if page_indices is not None:
            ir["pages"] = [pg for pg in ir["pages"] if pg["page_idx"] in page_indices]
        return ir

    data, base, manifest = _open_rp_container(p)
    root_node = manifest["root"]
    pkg_offsets, _thumb_offsets = _index_manifest_nodes(root_node)
    dd_info = _parse_design_document(data, base, root_node, pkg_offsets)

    assets: dict[str, dict[str, Any]] = {}
    asset_key_to_id: dict[str, str] = {}
    warnings: list[str] = []
    pages_ir: list[dict[str, Any]] = []
    for idx, (pid, trail) in enumerate(dd_info["ordered_pages"]):
        if page_indices is not None and idx not in page_indices:
            continue
        pages_ir.append(_extract_single_page(
            data,
            base,
            pkg_offsets,
            dd_info,
            idx,
            pid,
            trail,
            assets,
            asset_key_to_id,
            include_images=include_images,
            warnings=warnings,
        ))

    return {
        "file_name": p.name,
        "title": p.stem,
        "container": "bdom",
        "axure_version": dd_info["axure_version"],
        "page_count": len(dd_info["ordered_pages"]),
        "sitemap": dd_info["sitemap_tree"],
        "pages": pages_ir,
        "assets": assets,
        "warnings": warnings,
    }


def inspect_rp_file(path: Path | str) -> dict[str, Any]:
    """Fast metadata inspection (sitemap, page bounds, dynamic panel list, annotations, hotspots)."""
    ir = extract_rp_visual_ir(path, include_images=False)
    pages_summary: list[dict[str, Any]] = []
    for pg in ir["pages"]:
        pages_summary.append({
            "page_idx": pg["page_idx"],
            "page_id": pg["page_id"],
            "title": pg["title"],
            "trail": pg["trail"],
            "bounds": pg["bounds"],
            "dynamic_panels": pg["dynamic_panels"],
            "annotations": pg["annotations"],
            "links": pg["links"],
            "link_hotspots": pg["link_hotspots"],
            "widget_count": len(pg["widgets"]),
        })
    return {
        "file_name": ir["file_name"],
        "title": ir["title"],
        "container": ir["container"],
        "axure_version": ir["axure_version"],
        "page_count": ir["page_count"],
        "sitemap": ir["sitemap"],
        "pages": pages_summary,
        "warnings": ir["warnings"],
    }


# ---------------------------------------------------------------------------
# Pure SVG 1.1 Renderer
# ---------------------------------------------------------------------------

def _char_em_width(ch: str) -> float:
    if ch == " ":
        return 0.26
    if ch == "\t":
        return 1.00
    if ord(ch) > 127:
        eaw = unicodedata.east_asian_width(ch)
        if eaw in ("W", "F"):
            return 0.98
        return 0.62
    if ch.isupper():
        return 0.63
    if ch in "ilIj.,:;|!'`":
        return 0.26
    if ch in "mMwW@%#":
        return 0.80
    return 0.52


def _wrap_paragraph_runs(
    runs: list[dict[str, Any]],
    max_width: float,
    *,
    single_line_slack: bool = False,
) -> list[list[dict[str, Any]]]:
    """Split styled runs across explicit newlines and soft-wrapped CJK-aware lines."""
    max_sz = max((max(6.0, _safe_float(r.get("size"), 13.0)) for r in runs), default=13.0)
    slack = max(4.0, max_sz * (0.45 if single_line_slack else 0.22))
    limit = max(12.0, max_width + slack)
    lines: list[list[dict[str, Any]]] = []
    cur_line: list[dict[str, Any]] = []
    cur_w = 0.0

    def _flush() -> None:
        nonlocal cur_line, cur_w
        lines.append(cur_line)
        cur_line = []
        cur_w = 0.0

    def _append_seg(base_run: dict[str, Any], seg_text: str, seg_w: float) -> None:
        nonlocal cur_w
        if not seg_text:
            return
        if cur_line and cur_line[-1]["_style_key"] == base_run["_style_key"]:
            cur_line[-1]["text"] += seg_text
            cur_line[-1]["w"] += seg_w
        else:
            entry = dict(base_run)
            entry["text"] = seg_text
            entry["w"] = seg_w
            cur_line.append(entry)
        cur_w += seg_w

    for r in runs:
        raw_text = str(r.get("text") or "")
        if not raw_text:
            continue
        sz = max(6.0, _safe_float(r.get("size"), 13.0))
        style_key = (
            r.get("family"), sz, r.get("weight"), r.get("italic"),
            r.get("underline"), r.get("strike"), r.get("color"), r.get("opacity"),
        )
        base_run = dict(r)
        base_run["_style_key"] = style_key

        parts = raw_text.split("\n")
        for pi, part in enumerate(parts):
            if pi > 0:
                _flush()
            # Keep ASCII words together when possible while allowing CJK break per char
            tokens = re.findall(r"[A-Za-z0-9_./:-]+|.", part)
            for tok in tokens:
                tw = sum(_char_em_width(c) for c in tok) * sz
                if cur_line and cur_w + tw > limit:
                    if tok == " ":
                        _flush()
                        continue
                    if tw <= limit:
                        _flush()
                        _append_seg(base_run, tok, tw)
                        continue
                    # Oversized single token: wrap char by char
                    for ch in tok:
                        cw = _char_em_width(ch) * sz
                        if cur_line and cur_w + cw > limit:
                            _flush()
                        _append_seg(base_run, ch, cw)
                else:
                    _append_seg(base_run, tok, tw)
    if cur_line or not lines:
        _flush()
    return lines


def _build_bezier_path_d(
    subpaths: list[list[dict[str, Any]]],
    x: float,
    y: float,
    w: float,
    h: float,
    closed: bool,
) -> str:
    cmds: list[str] = []
    for sp in subpaths:
        if len(sp) < 2:
            continue
        p0 = sp[0]
        cmds.append(f"M {_fmt_num(x + p0['x'] * w)} {_fmt_num(y + p0['y'] * h)}")
        for i in range(len(sp) - 1):
            a = sp[i]
            b = sp[i + 1]
            if not a.get("seg", True):
                cmds.append(f"M {_fmt_num(x + b['x'] * w)} {_fmt_num(y + b['y'] * h)}")
                continue
            bx, by = x + b["x"] * w, y + b["y"] * h
            if a.get("hx") is not None and a.get("hy") is not None and b.get("lx") is not None and b.get("ly") is not None:
                cmds.append(
                    f"C {_fmt_num(x + a['hx'] * w)} {_fmt_num(y + a['hy'] * h)} "
                    f"{_fmt_num(x + b['lx'] * w)} {_fmt_num(y + b['ly'] * h)} "
                    f"{_fmt_num(bx)} {_fmt_num(by)}"
                )
            elif a.get("hx") is not None and a.get("hy") is not None:
                cmds.append(
                    f"Q {_fmt_num(x + a['hx'] * w)} {_fmt_num(y + a['hy'] * h)} "
                    f"{_fmt_num(bx)} {_fmt_num(by)}"
                )
            elif b.get("lx") is not None and b.get("ly") is not None:
                cmds.append(
                    f"Q {_fmt_num(x + b['lx'] * w)} {_fmt_num(y + b['ly'] * h)} "
                    f"{_fmt_num(bx)} {_fmt_num(by)}"
                )
            else:
                cmds.append(f"L {_fmt_num(bx)} {_fmt_num(by)}")
        last = sp[-1]
        if closed and last.get("seg", True):
            px0, py0 = x + p0["x"] * w, y + p0["y"] * h
            if last.get("hx") is not None and last.get("hy") is not None and p0.get("lx") is not None and p0.get("ly") is not None:
                cmds.append(
                    f"C {_fmt_num(x + last['hx'] * w)} {_fmt_num(y + last['hy'] * h)} "
                    f"{_fmt_num(x + p0['lx'] * w)} {_fmt_num(y + p0['ly'] * h)} "
                    f"{_fmt_num(px0)} {_fmt_num(py0)} Z"
                )
            else:
                cmds.append("Z")
    return " ".join(cmds)


def _rounded_rect_path_d(x: float, y: float, w: float, h: float, r: float, mask: int) -> str:
    """Build rectangle path honoring 4-bit corner visibility mask (TL=1, TR=2, BR=4, BL=8)."""
    mr = min(r, w / 2.0, h / 2.0)
    rtl = mr if (mask & 1) else 0.0
    rtr = mr if (mask & 2) else 0.0
    rbr = mr if (mask & 4) else 0.0
    rbl = mr if (mask & 8) else 0.0
    parts = [f"M {_fmt_num(x + rtl)} {_fmt_num(y)}"]
    parts.append(f"L {_fmt_num(x + w - rtr)} {_fmt_num(y)}")
    if rtr > 0:
        parts.append(f"A {_fmt_num(rtr)} {_fmt_num(rtr)} 0 0 1 {_fmt_num(x + w)} {_fmt_num(y + rtr)}")
    parts.append(f"L {_fmt_num(x + w)} {_fmt_num(y + h - rbr)}")
    if rbr > 0:
        parts.append(f"A {_fmt_num(rbr)} {_fmt_num(rbr)} 0 0 1 {_fmt_num(x + w - rbr)} {_fmt_num(y + h)}")
    parts.append(f"L {_fmt_num(x + rbl)} {_fmt_num(y + h)}")
    if rbl > 0:
        parts.append(f"A {_fmt_num(rbl)} {_fmt_num(rbl)} 0 0 1 {_fmt_num(x)} {_fmt_num(y + h - rbl)}")
    parts.append(f"L {_fmt_num(x)} {_fmt_num(y + rtl)}")
    if rtl > 0:
        parts.append(f"A {_fmt_num(rtl)} {_fmt_num(rtl)} 0 0 1 {_fmt_num(x + rtl)} {_fmt_num(y)}")
    parts.append("Z")
    return " ".join(parts)


def _dash_attr(pattern: int, sw: float) -> str:
    scale = max(1.0, sw)
    if pattern == 2:
        return f' stroke-dasharray="{_fmt_num(scale * 1.5)} {_fmt_num(scale * 2.0)}"'
    if pattern == 3:
        return f' stroke-dasharray="{_fmt_num(scale * 5.0)} {_fmt_num(scale * 3.0)}"'
    if pattern == 4:
        return f' stroke-dasharray="{_fmt_num(scale * 5.0)} {_fmt_num(scale * 2.5)} {_fmt_num(scale * 1.5)} {_fmt_num(scale * 2.5)}"'
    return ""


class _SvgBuilder:
    def __init__(
        self,
        assets: dict[str, dict[str, Any]],
        *,
        asset_mode: str = "inline",  # "inline" | "token"
        panel_states: dict[str, int] | None = None,
        emit_dp_slots: bool = False,
        id_prefix: str = "rp",
    ) -> None:
        self.assets = assets
        self.asset_mode = asset_mode
        self.panel_states = panel_states or {}
        self.emit_dp_slots = emit_dp_slots
        self.id_prefix = id_prefix
        self.defs: list[str] = []
        self.seq = 0
        self.marker_cache: dict[tuple[str, float, str], str] = {}

    def _next_id(self, kind: str) -> str:
        self.seq += 1
        return f"{self.id_prefix}_{kind}_{self.seq}"

    def _asset_href(self, asset_id: str) -> str | None:
        if asset_id not in self.assets:
            return None
        if self.asset_mode == "token":
            return f"{_ASSET_TOKEN_PREFIX}{asset_id}{_ASSET_TOKEN_SUFFIX}"
        a = self.assets[asset_id]
        mime = a.get("mime") or ""
        b64 = a.get("b64") or ""
        if mime not in _ALLOWED_IMAGE_MIMES or not b64:
            return None
        return f"data:{mime};base64,{b64}"

    def _register_gradient(self, fill: dict[str, Any]) -> str:
        gid = self._next_id("grad")
        stops_xml: list[str] = []
        for s in fill.get("stops") or []:
            op = _safe_float(s.get("opacity"), 1.0)
            op_attr = f' stop-opacity="{_fmt_num(op)}"' if op < 0.999 else ""
            stops_xml.append(
                f'<stop offset="{_fmt_num(s["offset"] * 100)}%" stop-color={_xml_quoteattr(s["color"])}{op_attr}/>'
            )
        self.defs.append(
            f'<linearGradient id="{gid}" x1="{_fmt_num(fill["x1"] * 100)}%" y1="{_fmt_num(fill["y1"] * 100)}%" '
            f'x2="{_fmt_num(fill["x2"] * 100)}%" y2="{_fmt_num(fill["y2"] * 100)}%">'
            + "".join(stops_xml)
            + "</linearGradient>"
        )
        return f"url(#{gid})"

    def _register_shadow(self, shadow: dict[str, Any]) -> str:
        fid = self._next_id("shd")
        std_dev = max(0.2, _safe_float(shadow.get("blur"), 0.0) * 0.5)
        self.defs.append(
            f'<filter id="{fid}" x="-30%" y="-30%" width="160%" height="160%">'
            f'<feDropShadow dx="{_fmt_num(shadow["dx"])}" dy="{_fmt_num(shadow["dy"])}" '
            f'stdDeviation="{_fmt_num(std_dev)}" flood-color={_xml_quoteattr(shadow["color"])} '
            f'flood-opacity="{_fmt_num(shadow["opacity"])}"/>'
            f"</filter>"
        )
        return f"url(#{fid})"

    def _register_arrow_marker(self, color: str, opacity: float, position: str) -> str:
        key = (color, round(opacity, 3), position)
        if key in self.marker_cache:
            return self.marker_cache[key]
        mid = self._next_id("arr")
        orient = "auto-start-reverse" if position == "start" else "auto"
        op_attr = f' fill-opacity="{_fmt_num(opacity)}"' if opacity < 0.999 else ""
        self.defs.append(
            f'<marker id="{mid}" markerWidth="8" markerHeight="8" refX="7" refY="4" '
            f'orient="{orient}" markerUnits="strokeWidth">'
            f'<path d="M 0 0 L 8 4 L 0 8 z" fill={_xml_quoteattr(color)}{op_attr}/>'
            f"</marker>"
        )
        self.marker_cache[key] = f"url(#{mid})"
        return self.marker_cache[key]

    def _register_clip(self, shape_el: str) -> str:
        cid = self._next_id("clip")
        self.defs.append(f'<clipPath id="{cid}">{shape_el}</clipPath>')
        return f"url(#{cid})"

    def _fill_attrs(self, fill: dict[str, Any] | None) -> str:
        if not fill or fill.get("type") == "none":
            return ' fill="none"'
        if fill.get("type") == "solid":
            op = _safe_float(fill.get("opacity"), 1.0)
            op_attr = f' fill-opacity="{_fmt_num(op)}"' if op < 0.999 else ""
            return f' fill={_xml_quoteattr(fill["color"])}{op_attr}'
        if fill.get("type") == "linear-gradient":
            return f' fill="{self._register_gradient(fill)}"'
        return ' fill="none"'

    def _render_text(
        self,
        paras: list[dict[str, Any]],
        x: float,
        y: float,
        w: float,
        h: float,
        style: dict[str, Any],
        *,
        pad_left_override: float | None = None,
        pad_right_override: float | None = None,
    ) -> str:
        if not paras:
            return ""
        pl = pad_left_override if pad_left_override is not None else _safe_float(style.get("pad_left"), 2.0)
        pr = pad_right_override if pad_right_override is not None else _safe_float(style.get("pad_right"), 2.0)
        pt = _safe_float(style.get("pad_top"), 2.0)
        pb = _safe_float(style.get("pad_bottom"), 2.0)
        inner_w = max(8.0, w - pl - pr)
        inner_h = max(0.0, h - pt - pb)

        rendered_lines: list[tuple[int, float, float, list[dict[str, Any]]]] = []
        for p in paras:
            p_halign = int(p.get("h_align") if p.get("h_align") is not None else style.get("h_align", 1))
            p_ls = _safe_float(p.get("line_spacing"), 0.0)
            p_runs = p.get("runs") or []
            p_max_sz = max((max(6.0, _safe_float(r.get("size"), 13.0)) for r in p_runs), default=13.0)
            has_nl = any("\n" in str(r.get("text") or "") for r in p_runs)
            is_single_box = (not has_nl) and len(paras) == 1 and h > 0 and h <= p_max_sz * 1.65
            wrapped = _wrap_paragraph_runs(p_runs, inner_w, single_line_slack=is_single_box)
            for wl in wrapped:
                max_sz = max((_safe_float(r.get("size"), 13.0) for r in wl), default=13.0)
                lh = max(p_ls, max_sz * 1.25) if p_ls > 0 else max_sz * 1.32
                line_w = sum(_safe_float(r.get("w"), 0.0) for r in wl)
                rendered_lines.append((p_halign, lh, line_w, wl))

        if not rendered_lines:
            return ""
        total_h = sum(item[1] for item in rendered_lines)
        valign = int(style.get("v_align") if style.get("v_align") is not None else 1)
        if valign == 0 or h <= 0:
            cur_y = y + pt
        elif valign == 2:
            cur_y = y + pt + max(0.0, inner_h - total_h)
        else:
            cur_y = y + pt + (inner_h - total_h) * 0.5

        parts: list[str] = []
        for p_halign, lh, _line_w, wl in rendered_lines:
            max_sz = max((_safe_float(r.get("size"), 13.0) for r in wl), default=13.0)
            baseline_y = cur_y + (lh - max_sz) * 0.5 + max_sz * 0.84
            cur_y += lh
            if p_halign == 0:
                tx = x + pl
                anchor = "start"
            elif p_halign == 2:
                tx = x + w - pr
                anchor = "end"
            else:
                tx = x + pl + inner_w * 0.5
                anchor = "middle"

            tspans: list[str] = []
            for r in wl:
                txt = str(r.get("text") or "")
                if not txt:
                    continue
                fam = _normalize_font_family(r.get("family"))
                sz = max(6.0, _safe_float(r.get("size"), 13.0))
                wt = int(r.get("weight") or 400)
                col = str(r.get("color") or "#333333")
                op = _safe_float(r.get("opacity"), 1.0)
                decos: list[str] = []
                if r.get("underline"):
                    decos.append("underline")
                if r.get("strike"):
                    decos.append("line-through")
                attrs = [
                    f'font-family={_xml_quoteattr(fam)}',
                    f'font-size="{_fmt_num(sz)}"',
                    f'fill={_xml_quoteattr(col)}',
                ]
                if wt != 400:
                    attrs.append(f'font-weight="{wt}"')
                if r.get("italic"):
                    attrs.append('font-style="italic"')
                if op < 0.999:
                    attrs.append(f'fill-opacity="{_fmt_num(op)}"')
                if decos:
                    attrs.append(f'text-decoration="{" ".join(decos)}"')
                tspans.append(f'<tspan {" ".join(attrs)}>{_xml_escape(txt)}</tspan>')
            if tspans:
                parts.append(
                    f'<text x="{_fmt_num(tx)}" y="{_fmt_num(baseline_y)}" '
                    f'text-anchor="{anchor}" xml:space="preserve">'
                    + "".join(tspans)
                    + "</text>"
                )
        return "".join(parts)

    def render_widgets(self, widgets: list[dict[str, Any]]) -> str:
        out: list[str] = []
        for w in widgets:
            out.append(self.render_widget(w))
        return "".join(out)

    def render_widget(self, wg: dict[str, Any]) -> str:
        wtype = wg.get("type")
        x = _safe_float(wg.get("x"), 0.0)
        y = _safe_float(wg.get("y"), 0.0)
        w = max(0.0, _safe_float(wg.get("w"), 0.0))
        h = max(0.0, _safe_float(wg.get("h"), 0.0))
        style = wg.get("style") or {}

        if wtype == "dynamic_panel":
            dp_id = str(wg.get("id") or "")
            states = wg.get("states") or []
            if not states:
                return ""
            dp_op = _safe_float(wg.get("opacity"), 1.0)
            dp_shadow = style.get("outer_shadow")
            dp_filter = f' filter="{self._register_shadow(dp_shadow)}"' if isinstance(dp_shadow, dict) else ""
            dp_cr = max(0.0, _safe_float(style.get("corner_radius"), 0.0))
            dp_cmask = int(style.get("corner_mask") if style.get("corner_mask") is not None else 15)
            dp_bw = max(0.0, _safe_float(style.get("border_width"), 0.0))
            dp_bc = style.get("border_color")
            dp_bo = _safe_float(style.get("border_opacity"), 1.0)
            dp_bmask = int(style.get("border_mask") if style.get("border_mask") is not None else 15)
            dp_lpat = int(style.get("line_pattern") or 1)
            dp_fill = style.get("fill")
            dp_has_stroke = bool(dp_bc) and dp_bw > 0 and dp_bmask != 0
            dp_stroke = ""
            if dp_has_stroke and dp_bmask == 15:
                so_attr = f' stroke-opacity="{_fmt_num(dp_bo)}"' if dp_bo < 0.999 else ""
                dp_stroke = f' stroke={_xml_quoteattr(dp_bc)} stroke-width="{_fmt_num(dp_bw)}"{so_attr}{_dash_attr(dp_lpat, dp_bw)}'

            g_attrs = [f'transform="translate({_fmt_num(x)} {_fmt_num(y)})"']
            if dp_op < 0.999:
                g_attrs.append(f'opacity="{_fmt_num(dp_op)}"')

            # Panel box background + border rendered behind clipped children
            dp_bg_svg = ""
            dp_border_overlay = ""
            clip_url = ""
            if w > 0 and h > 0:
                if dp_cr > 0 and dp_cmask != 15:
                    d_box = _rounded_rect_path_d(0.0, 0.0, w, h, dp_cr, dp_cmask)
                    fill_attr = self._fill_attrs(dp_fill)
                    if fill_attr != ' fill="none"' or dp_stroke or dp_filter:
                        dp_bg_svg = f'<path d="{d_box}"{fill_attr}{dp_stroke}{dp_filter}/>'
                    if wg.get("clip"):
                        clip_url = self._register_clip(f'<path d="{d_box}"/>')
                else:
                    r_attr = f' rx="{_fmt_num(min(dp_cr, w * 0.5, h * 0.5))}"' if dp_cr > 0 else ""
                    fill_attr = self._fill_attrs(dp_fill)
                    if fill_attr != ' fill="none"' or dp_stroke or dp_filter:
                        dp_bg_svg = (
                            f'<rect x="0" y="0" width="{_fmt_num(w)}" height="{_fmt_num(h)}"'
                            f"{r_attr}{fill_attr}{dp_stroke}{dp_filter}/>"
                        )
                    if wg.get("clip"):
                        clip_url = self._register_clip(
                            f'<rect x="0" y="0" width="{_fmt_num(w)}" height="{_fmt_num(h)}"{r_attr}/>'
                        )
                if dp_has_stroke and dp_bmask != 15:
                    so_attr = f' stroke-opacity="{_fmt_num(dp_bo)}"' if dp_bo < 0.999 else ""
                    da = _dash_attr(dp_lpat, dp_bw)
                    segs: list[str] = []
                    if dp_bmask & 1:
                        segs.append(f"M 0 0 L {_fmt_num(w)} 0")
                    if dp_bmask & 2:
                        segs.append(f"M {_fmt_num(w)} 0 L {_fmt_num(w)} {_fmt_num(h)}")
                    if dp_bmask & 4:
                        segs.append(f"M 0 {_fmt_num(h)} L {_fmt_num(w)} {_fmt_num(h)}")
                    if dp_bmask & 8:
                        segs.append(f"M 0 0 L 0 {_fmt_num(h)}")
                    if segs:
                        dp_border_overlay = (
                            f'<path d="{" ".join(segs)}" fill="none" stroke={_xml_quoteattr(dp_bc)} '
                            f'stroke-width="{_fmt_num(dp_bw)}"{so_attr}{da}/>'
                        )

            clip_open = f'<g clip-path="{clip_url}">' if clip_url else ""
            clip_close = "</g>" if clip_url else ""
            if self.emit_dp_slots and len(states) > 1:
                slot_id = _sanitize_id(dp_id, "dp")
                return (
                    f'<g {" ".join(g_attrs)}>{dp_bg_svg}{clip_open}'
                    + _DP_SLOT_RE_TMPL.format(slot_id=slot_id)
                    + f"{clip_close}{dp_border_overlay}</g>"
                )
            sel_idx = int(self.panel_states.get(dp_id, 0) or 0)
            if sel_idx < 0 or sel_idx >= len(states):
                sel_idx = 0
            st_obj = states[sel_idx]
            st_bg_svg = ""
            st_bg = st_obj.get("bg")
            if isinstance(st_bg, dict) and st_bg.get("type") in {"solid", "linear-gradient"} and w > 0 and h > 0:
                st_bg_svg = f'<rect x="0" y="0" width="{_fmt_num(w)}" height="{_fmt_num(h)}"{self._fill_attrs(st_bg)}/>'
            inner = self.render_widgets(st_obj.get("widgets") or [])
            return f'<g {" ".join(g_attrs)}>{dp_bg_svg}{clip_open}{st_bg_svg}{inner}{clip_close}{dp_border_overlay}</g>'

        # Skip zero-area shapes with no text
        paras = wg.get("paragraphs") or []
        if w <= 0 and h <= 0 and not paras:
            return ""

        bw = max(0.0, _safe_float(style.get("border_width"), 0.0))
        bc = style.get("border_color")
        bo = _safe_float(style.get("border_opacity"), 1.0)
        bmask = int(style.get("border_mask") if style.get("border_mask") is not None else 15)
        lpat = int(style.get("line_pattern") or 1)
        cr = max(0.0, _safe_float(style.get("corner_radius"), 0.0))
        cmask = int(style.get("corner_mask") if style.get("corner_mask") is not None else 15)
        opacity = _safe_float(style.get("opacity"), 1.0)
        rotation = _safe_float(style.get("rotation"), 0.0)
        shadow = style.get("outer_shadow")
        img_id = style.get("image_id")

        has_stroke = bool(bc) and bw > 0 and bmask != 0
        stroke_full = ""
        if has_stroke and (bmask == 15 or wg.get("control_points")):
            so_attr = f' stroke-opacity="{_fmt_num(bo)}"' if bo < 0.999 else ""
            stroke_full = f' stroke={_xml_quoteattr(bc)} stroke-width="{_fmt_num(bw)}"{so_attr}{_dash_attr(lpat, bw)}'

        g_attrs: list[str] = []
        if opacity < 0.999:
            g_attrs.append(f'opacity="{_fmt_num(opacity)}"')
        if abs(rotation) > 0.05:
            cx = x + w * 0.5
            cy = y + h * 0.5
            g_attrs.append(f'transform="rotate({_fmt_num(rotation)} {_fmt_num(cx)} {_fmt_num(cy)})"')
        links = wg.get("links") or []
        first_page_link = next((a for a in links if a.get("kind") == "page"), None)
        if first_page_link is not None:
            g_attrs.append(f'data-link-page-idx="{int(first_page_link["target_page_idx"])}"')

        body_parts: list[str] = []
        filter_attr = f' filter="{self._register_shadow(shadow)}"' if isinstance(shadow, dict) else ""

        cp = wg.get("control_points")
        if wtype == "line":
            if cp:
                d = _build_bezier_path_d(cp, x, y, max(w, 0.0), max(h, 0.0), False)
            else:
                if int(wg.get("shape") or 0) == 30:
                    d = f"M {_fmt_num(x + w * 0.5)} {_fmt_num(y)} L {_fmt_num(x + w * 0.5)} {_fmt_num(y + h)}"
                else:
                    d = f"M {_fmt_num(x)} {_fmt_num(y + h * 0.5)} L {_fmt_num(x + w)} {_fmt_num(y + h * 0.5)}"
            line_col = bc or "#64748b"
            line_w = max(1.0, bw)
            so_attr = f' stroke-opacity="{_fmt_num(bo)}"' if bo < 0.999 else ""
            m_attrs = ""
            if int(style.get("arrow_start") or 1) > 1:
                m_attrs += f' marker-start="{self._register_arrow_marker(line_col, bo, "start")}"'
            if int(style.get("arrow_end") or 1) > 1:
                m_attrs += f' marker-end="{self._register_arrow_marker(line_col, bo, "end")}"'
            body_parts.append(
                f'<path d="{d}" fill="none" stroke={_xml_quoteattr(line_col)} '
                f'stroke-width="{_fmt_num(line_w)}"{so_attr}{_dash_attr(lpat, line_w)}{m_attrs}{filter_attr}/>'
            )
        elif wtype in ("checkbox", "radio"):
            ind_sz = min(16.0, max(12.0, h * 0.65)) if h > 0 else 14.0
            iy = y + (h - ind_sz) * 0.5 if h > ind_sz else y
            align_right = bool(wg.get("align_right"))
            ix = (x + w - ind_sz) if (align_right and w > ind_sz) else x
            selected = bool(wg.get("selected"))
            stroke_c = "#2563eb" if selected else "#64748b"
            if wtype == "checkbox":
                fill_c = "#2563eb" if selected else "#ffffff"
                body_parts.append(
                    f'<rect x="{_fmt_num(ix)}" y="{_fmt_num(iy)}" width="{_fmt_num(ind_sz)}" height="{_fmt_num(ind_sz)}" '
                    f'rx="2.5" fill="{fill_c}" stroke="{stroke_c}" stroke-width="1.4"/>'
                )
                if selected:
                    cx0, cy0 = ix + ind_sz * 0.22, iy + ind_sz * 0.52
                    cx1, cy1 = ix + ind_sz * 0.42, iy + ind_sz * 0.74
                    cx2, cy2 = ix + ind_sz * 0.78, iy + ind_sz * 0.28
                    body_parts.append(
                        f'<path d="M {_fmt_num(cx0)} {_fmt_num(cy0)} L {_fmt_num(cx1)} {_fmt_num(cy1)} '
                        f'L {_fmt_num(cx2)} {_fmt_num(cy2)}" fill="none" stroke="#ffffff" '
                        f'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
                    )
            else:
                rcx, rcy, rr = ix + ind_sz * 0.5, iy + ind_sz * 0.5, ind_sz * 0.5
                body_parts.append(
                    f'<circle cx="{_fmt_num(rcx)}" cy="{_fmt_num(rcy)}" r="{_fmt_num(rr)}" '
                    f'fill="#ffffff" stroke="{stroke_c}" stroke-width="1.4"/>'
                )
                if selected:
                    body_parts.append(
                        f'<circle cx="{_fmt_num(rcx)}" cy="{_fmt_num(rcy)}" r="{_fmt_num(rr * 0.5)}" fill="#2563eb"/>'
                    )
            if paras:
                pad_l = 0.0 if align_right else (ind_sz + 6.0)
                pad_r = (ind_sz + 6.0) if align_right else 0.0
                body_parts.append(self._render_text(paras, x, y, w, h, style, pad_left_override=pad_l, pad_right_override=pad_r))
        else:
            fill_obj = style.get("fill")
            # For pure image placeholders without fill, skip fill rect
            clip_shape_el: str | None = None
            if cp:
                closed = bool(wg.get("closed", True))
                d = _build_bezier_path_d(cp, x, y, w, h, closed)
                fill_attr = self._fill_attrs(fill_obj) if closed else ' fill="none"'
                if fill_attr != ' fill="none"' or stroke_full or filter_attr:
                    body_parts.append(f'<path d="{d}"{fill_attr}{stroke_full}{filter_attr}/>')
                if closed:
                    clip_shape_el = f'<path d="{d}"/>'
            elif cr > 0 and cmask != 15 and w > 0 and h > 0:
                d = _rounded_rect_path_d(x, y, w, h, cr, cmask)
                fill_attr = self._fill_attrs(fill_obj)
                if fill_attr != ' fill="none"' or stroke_full or filter_attr:
                    body_parts.append(f'<path d="{d}"{fill_attr}{stroke_full}{filter_attr}/>')
                clip_shape_el = f'<path d="{d}"/>'
            elif w > 0 and h > 0:
                r_attr = f' rx="{_fmt_num(min(cr, w * 0.5, h * 0.5))}"' if cr > 0 else ""
                fill_attr = self._fill_attrs(fill_obj)
                if fill_attr != ' fill="none"' or stroke_full or filter_attr:
                    body_parts.append(
                        f'<rect x="{_fmt_num(x)}" y="{_fmt_num(y)}" width="{_fmt_num(w)}" height="{_fmt_num(h)}"'
                        f"{r_attr}{fill_attr}{stroke_full}{filter_attr}/>"
                    )
                if cr > 0:
                    clip_shape_el = (
                        f'<rect x="{_fmt_num(x)}" y="{_fmt_num(y)}" width="{_fmt_num(w)}" height="{_fmt_num(h)}"{r_attr}/>'
                    )
                # Selective per-side borders (top=1, right=2, bottom=4, left=8)
                if has_stroke and bmask != 15:
                    so_attr = f' stroke-opacity="{_fmt_num(bo)}"' if bo < 0.999 else ""
                    da = _dash_attr(lpat, bw)
                    segs: list[str] = []
                    if bmask & 1:
                        segs.append(f"M {_fmt_num(x)} {_fmt_num(y)} L {_fmt_num(x + w)} {_fmt_num(y)}")
                    if bmask & 2:
                        segs.append(f"M {_fmt_num(x + w)} {_fmt_num(y)} L {_fmt_num(x + w)} {_fmt_num(y + h)}")
                    if bmask & 4:
                        segs.append(f"M {_fmt_num(x)} {_fmt_num(y + h)} L {_fmt_num(x + w)} {_fmt_num(y + h)}")
                    if bmask & 8:
                        segs.append(f"M {_fmt_num(x)} {_fmt_num(y)} L {_fmt_num(x)} {_fmt_num(y + h)}")
                    if segs:
                        body_parts.append(
                            f'<path d="{" ".join(segs)}" fill="none" stroke={_xml_quoteattr(bc)} '
                            f'stroke-width="{_fmt_num(bw)}"{so_attr}{da}/>'
                        )

            # Embedded raster/vector image (ImageBox OR VectorShape with 0x001b image)
            if img_id and w > 0 and h > 0:
                href = self._asset_href(str(img_id))
                if href:
                    clip_attr = f' clip-path="{self._register_clip(clip_shape_el)}"' if clip_shape_el else ""
                    body_parts.append(
                        f'<image x="{_fmt_num(x)}" y="{_fmt_num(y)}" width="{_fmt_num(w)}" height="{_fmt_num(h)}" '
                        f'preserveAspectRatio="none" href={_xml_quoteattr(href)}{clip_attr}/>'
                    )
            elif wtype == "image" and w > 0 and h > 0 and not paras:
                # Empty ImageBox wireframe placeholder
                body_parts.append(
                    f'<rect x="{_fmt_num(x)}" y="{_fmt_num(y)}" width="{_fmt_num(w)}" height="{_fmt_num(h)}" '
                    f'fill="#f1f5f9" stroke="#cbd5e1" stroke-width="1"/>'
                    f'<path d="M {_fmt_num(x)} {_fmt_num(y)} L {_fmt_num(x + w)} {_fmt_num(y + h)} '
                    f'M {_fmt_num(x + w)} {_fmt_num(y)} L {_fmt_num(x)} {_fmt_num(y + h)}" '
                    f'stroke="#cbd5e1" stroke-width="1"/>'
                )

            # Rich text
            if paras:
                txt_svg = self._render_text(paras, x, y, w, h, style)
                if txt_svg:
                    body_parts.append(txt_svg)

        if not body_parts:
            return ""
        joined = "".join(body_parts)
        if g_attrs:
            return f'<g {" ".join(g_attrs)}>{joined}</g>'
        return joined


def _render_page_svg_internal(
    ir: dict[str, Any],
    page: dict[str, Any],
    *,
    panel_states: dict[str, int] | None = None,
    asset_mode: str = "inline",
    emit_dp_slots: bool = False,
) -> tuple[str, dict[str, list[str]]]:
    bounds = page.get("bounds") or {"x": 0.0, "y": 0.0, "w": 800.0, "h": 600.0}
    vx = _safe_float(bounds.get("x"), 0.0)
    vy = _safe_float(bounds.get("y"), 0.0)
    vw = max(100.0, _safe_float(bounds.get("w"), 800.0))
    vh = max(100.0, _safe_float(bounds.get("h"), 600.0))
    assets = ir.get("assets") or {}
    id_prefix = f"p{int(page.get('page_idx') or 0)}"
    builder = _SvgBuilder(
        assets,
        asset_mode=asset_mode,
        panel_states=panel_states,
        emit_dp_slots=emit_dp_slots,
        id_prefix=id_prefix,
    )

    bg = page.get("bg") or {"type": "solid", "color": "#ffffff", "opacity": 1.0}
    bg_el = f'<rect x="{_fmt_num(vx)}" y="{_fmt_num(vy)}" width="{_fmt_num(vw)}" height="{_fmt_num(vh)}"{builder._fill_attrs(bg)}/>'
    if bg.get("image_id"):
        href = builder._asset_href(str(bg["image_id"]))
        if href:
            bg_el += (
                f'<image x="{_fmt_num(vx)}" y="{_fmt_num(vy)}" width="{_fmt_num(vw)}" height="{_fmt_num(vh)}" '
                f'preserveAspectRatio="xMidYMin slice" href={_xml_quoteattr(href)}/>'
            )

    body = builder.render_widgets(page.get("widgets") or [])

    dp_fragments: dict[str, list[str]] = {}
    if emit_dp_slots:
        def _collect_dp(wlist: list[dict[str, Any]]) -> None:
            for wg in wlist:
                if wg.get("type") == "dynamic_panel":
                    states = wg.get("states") or []
                    if len(states) > 1:
                        slot_id = _sanitize_id(str(wg.get("id") or ""), "dp")
                        frags: list[str] = []
                        for s_idx, st in enumerate(states):
                            fb = _SvgBuilder(
                                assets,
                                asset_mode=asset_mode,
                                panel_states=panel_states,
                                emit_dp_slots=False,
                                id_prefix=f"{id_prefix}_{slot_id}_s{s_idx}",
                            )
                            sbg_svg = ""
                            s_bg = st.get("bg")
                            dp_w = max(0.0, _safe_float(wg.get("w"), 0.0))
                            dp_h = max(0.0, _safe_float(wg.get("h"), 0.0))
                            if isinstance(s_bg, dict) and s_bg.get("type") in {"solid", "linear-gradient"} and dp_w > 0 and dp_h > 0:
                                sbg_svg = f'<rect x="0" y="0" width="{_fmt_num(dp_w)}" height="{_fmt_num(dp_h)}"{fb._fill_attrs(s_bg)}/>'
                            sbody = sbg_svg + fb.render_widgets(st.get("widgets") or [])
                            if fb.defs:
                                sbody = f'<defs>{"".join(fb.defs)}</defs>{sbody}'
                            frags.append(sbody)
                        dp_fragments[slot_id] = frags
                    elif states:
                        _collect_dp(states[0].get("widgets") or [])
        _collect_dp(page.get("widgets") or [])

    defs_block = f'<defs>{"".join(builder.defs)}</defs>' if builder.defs else ""
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'viewBox="{_fmt_num(vx)} {_fmt_num(vy)} {_fmt_num(vw)} {_fmt_num(vh)}" '
        f'width="{_fmt_num(vw)}" height="{_fmt_num(vh)}">'
        f"{defs_block}{bg_el}{body}</svg>"
    )
    return svg, dp_fragments


def render_rp_page_svg(
    ir: dict[str, Any],
    page_idx: int,
    *,
    panel_states: dict[str, int] | None = None,
) -> str:
    """Render one page from an extracted Visual IR into a self-contained SVG 1.1 string."""
    page = next((pg for pg in (ir.get("pages") or []) if int(pg.get("page_idx", -1)) == page_idx), None)
    if page is None:
        raise IndexError(f"Page index {page_idx} not found in .rp Visual IR")
    svg, _ = _render_page_svg_internal(ir, page, panel_states=panel_states, asset_mode="inline", emit_dp_slots=False)
    return svg


def render_rp_page_svg_by_index(
    path: Path | str,
    page_idx: int,
    *,
    panel_states: dict[str, int] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Fast single-page SVG renderer that decodes ONLY DesignDocument + the target page."""
    ir = extract_rp_visual_ir(path, page_indices={int(page_idx)}, include_images=True)
    if not ir["pages"]:
        raise IndexError(f"Page index {page_idx} out of range (total pages: {ir['page_count']})")
    page = ir["pages"][0]
    svg = render_rp_page_svg(ir, int(page_idx), panel_states=panel_states)
    meta = {
        "page_idx": page["page_idx"],
        "title": page["title"],
        "trail": page["trail"],
        "bounds": page["bounds"],
        "page_count": ir["page_count"],
        "dynamic_panels": page["dynamic_panels"],
        "annotations": page["annotations"],
        "links": page["links"],
        "link_hotspots": page["link_hotspots"],
    }
    return svg, meta


def render_rp_page_cached(
    path: Path | str,
    *,
    output_dir: Path,
    aid: str,
    rev: int,
    page_idx: int,
    panel_states: dict[str, int] | None = None,
) -> Path:
    """Render a single page SVG with disk caching keyed by ``(aid, rev, page_idx, panel_states)``."""
    clean_ps = {str(k): int(v) for k, v in sorted((panel_states or {}).items()) if isinstance(v, (int, float)) or str(v).isdigit()}
    ps_hash = hashlib.sha256(json.dumps(clean_ps, sort_keys=True).encode("utf-8")).hexdigest()[:10] if clean_ps else "default"
    cache_dir = Path(output_dir) / aid / f"rev_{int(rev)}"
    cache_file = cache_dir / f"page-{int(page_idx)}-{ps_hash}.svg"
    if cache_file.is_file():
        return cache_file
    svg, _ = render_rp_page_svg_by_index(path, int(page_idx), panel_states=clean_ps)
    cache_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(cache_file, svg)
    return cache_file


# ---------------------------------------------------------------------------
# Single-File Offline Interactive HTML5 Prototype Renderer
# ---------------------------------------------------------------------------

def render_rp_html(ir: dict[str, Any]) -> str:
    """Render all pages in a Visual IR into a self-contained offline interactive HTML5 file."""
    assets_out: dict[str, str] = {}
    for aid, info in (ir.get("assets") or {}).items():
        mime = str(info.get("mime") or "")
        b64 = str(info.get("b64") or "")
        if mime in _ALLOWED_IMAGE_MIMES and b64:
            assets_out[aid] = f"data:{mime};base64,{b64}"

    pages_out: list[dict[str, Any]] = []
    for pg in ir.get("pages") or []:
        svg_tmpl, dp_frags = _render_page_svg_internal(
            ir,
            pg,
            panel_states=None,
            asset_mode="token",
            emit_dp_slots=bool(pg.get("dynamic_panels")),
        )
        dp_out = []
        for dp in pg.get("dynamic_panels") or []:
            slot_id = _sanitize_id(str(dp.get("id") or ""), "dp")
            dp_out.append({
                "id": dp["id"],
                "slot_id": slot_id,
                "name": dp["name"],
                "states": dp["states"],
            })
        pages_out.append({
            "page_idx": pg["page_idx"],
            "title": pg["title"],
            "trail": pg["trail"],
            "bounds": pg["bounds"],
            "svg_tmpl": svg_tmpl,
            "dp_frags": dp_frags,
            "dynamic_panels": dp_out,
            "annotations": pg.get("annotations") or [],
            "links": pg.get("links") or [],
            "link_hotspots": pg.get("link_hotspots") or [],
        })

    payload = {
        "title": ir.get("title") or "Axure RP 原型",
        "file_name": ir.get("file_name") or "",
        "axure_version": ir.get("axure_version") or "",
        "page_count": len(pages_out),
        "sitemap": ir.get("sitemap") or [],
        "pages": pages_out,
        "assets": assets_out,
        "warnings": ir.get("warnings") or [],
    }
    data_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    safe_title = _html.escape(f"{payload['title']} · Axure RP 原型预览")
    return _HTML_TEMPLATE.replace("__WCTX_RP_TITLE__", safe_title).replace("__WCTX_RP_DATA_JSON__", data_json)


_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>__WCTX_RP_TITLE__</title>
<style>
  :root {
    --bg: #eef2f6;
    --surface: #ffffff;
    --border: #d8e0ea;
    --text: #0f172a;
    --muted: #64748b;
    --accent: #2563eb;
    --accent-soft: #eff6ff;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Segoe UI", sans-serif;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; height: 100%; font-family: var(--sans); background: var(--bg); color: var(--text); font-size: 13px; overflow: hidden; }
  .app { display: flex; flex-direction: column; height: 100vh; }
  .topbar {
    height: 48px; flex: 0 0 48px; background: var(--surface); border-bottom: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 0 12px;
  }
  .tb-group { display: flex; align-items: center; gap: 6px; min-width: 0; }
  .brand { font-weight: 700; font-size: 14px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 280px; }
  .badge { font-size: 11px; color: var(--accent); background: var(--accent-soft); padding: 2px 7px; border-radius: 999px; font-weight: 600; white-space: nowrap; }
  .crumb { font-size: 12px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 300px; }
  .btn {
    border: 1px solid var(--border); background: var(--surface); color: var(--text); border-radius: 7px;
    padding: 4px 10px; font-size: 12px; cursor: pointer; white-space: nowrap; line-height: 1.4;
  }
  .btn:hover:not(:disabled) { background: #f8fafc; border-color: #cbd5e1; }
  .btn:disabled { opacity: 0.45; cursor: not-allowed; }
  .btn-primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  .btn-primary:hover:not(:disabled) { background: #1d4ed8; }
  .main { flex: 1 1 auto; display: flex; min-height: 0; overflow: hidden; }
  .sidebar {
    width: 256px; flex: 0 0 256px; background: var(--surface); border-right: 1px solid var(--border);
    display: flex; flex-direction: column; min-height: 0;
  }
  .sidebar.hidden { display: none; }
  .sidebar-head { padding: 10px; border-bottom: 1px solid var(--border); }
  .search {
    width: 100%; border: 1px solid var(--border); border-radius: 7px; padding: 6px 9px;
    font-size: 12px; outline: none; background: #f8fafc;
  }
  .search:focus { border-color: var(--accent); background: #fff; }
  .tree { flex: 1 1 auto; overflow-y: auto; padding: 6px 0; }
  .tree-row {
    display: flex; align-items: center; gap: 6px; padding: 6px 10px; cursor: pointer;
    color: var(--text); font-size: 12px; border-left: 3px solid transparent; user-select: none;
  }
  .tree-row:hover { background: #f1f5f9; }
  .tree-row.active { background: var(--accent-soft); color: var(--accent); font-weight: 600; border-left-color: var(--accent); }
  .tree-row.folder { color: var(--muted); font-weight: 600; cursor: default; }
  .canvas-wrap {
    flex: 1 1 auto; overflow: auto; display: flex; align-items: flex-start; justify-content: center;
    padding: 20px; position: relative; min-width: 0;
  }
  .stage {
    position: relative; background: #ffffff; box-shadow: 0 6px 24px rgba(15, 23, 42, 0.12);
    border-radius: 2px; flex: 0 0 auto; line-height: 0;
  }
  .stage img { display: block; width: 100%; height: 100%; pointer-events: none; user-select: none; }
  .hotspot {
    position: absolute; cursor: pointer; background: transparent; border: 1px solid transparent;
    padding: 0; margin: 0; transition: background 0.12s, border-color 0.12s;
  }
  .hotspot:hover { background: rgba(37, 99, 235, 0.12); border-color: rgba(37, 99, 235, 0.6); }
  .inspector {
    width: 280px; flex: 0 0 280px; background: var(--surface); border-left: 1px solid var(--border);
    overflow-y: auto; padding: 12px; display: flex; flex-direction: column; gap: 14px;
  }
  .inspector.hidden { display: none; }
  .sec-title { font-size: 11px; font-weight: 700; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; margin-bottom: 6px; }
  .note-card {
    background: #fffbeb; border: 1px solid #fde68a; border-radius: 8px; padding: 8px 10px;
    font-size: 12px; line-height: 1.5; color: #78350f; margin-bottom: 6px; word-break: break-word;
  }
  .dp-row { display: flex; flex-direction: column; gap: 4px; margin-bottom: 8px; }
  .dp-label { font-size: 12px; font-weight: 600; color: var(--text); }
  .dp-select { border: 1px solid var(--border); border-radius: 6px; padding: 5px 8px; font-size: 12px; background: #fff; }
  .link-pill {
    display: inline-block; border: 1px solid var(--border); border-radius: 999px; padding: 3px 9px;
    margin: 0 4px 4px 0; font-size: 12px; color: var(--accent); background: var(--accent-soft); cursor: pointer;
    text-decoration: none;
  }
  .link-pill:hover { border-color: var(--accent); }
  .empty { color: var(--muted); font-size: 12px; }
</style>
</head>
<body>
<div class="app">
  <header class="topbar">
    <div class="tb-group">
      <button class="btn" id="btnToggleTree" title="切换页面目录">目录</button>
      <button class="btn" id="btnBack" title="返回上一页">←</button>
      <span class="brand" id="appTitle"></span>
      <span class="badge" id="appVer"></span>
      <span class="crumb" id="pageCrumb"></span>
    </div>
    <div class="tb-group">
      <button class="btn" id="btnPrev" title="上一页">上一页</button>
      <button class="btn" id="btnNext" title="下一页">下一页</button>
      <button class="btn" id="btnZoomOut">−</button>
      <span id="zoomLabel" style="min-width:44px;text-align:center;font-family:var(--mono);font-size:12px;">适应</span>
      <button class="btn" id="btnZoomIn">+</button>
      <button class="btn" id="btnFit">适应</button>
      <button class="btn" id="btn100">100%</button>
      <button class="btn btn-primary" id="btnDlSvg">下载 SVG</button>
      <button class="btn" id="btnToggleInsp">批注/面板</button>
    </div>
  </header>
  <div class="main">
    <aside class="sidebar" id="sidebar">
      <div class="sidebar-head">
        <input type="search" class="search" id="treeSearch" placeholder="搜索页面..." />
      </div>
      <nav class="tree" id="tree"></nav>
    </aside>
    <main class="canvas-wrap" id="canvasWrap">
      <div class="stage" id="stage">
        <img id="pageImg" alt="Axure RP 页面预览" />
        <div id="hotspotLayer"></div>
      </div>
    </main>
    <aside class="inspector" id="inspector">
      <div id="dpSection"></div>
      <div id="annSection"></div>
      <div id="linkSection"></div>
    </aside>
  </div>
</div>
<script id="rpData" type="application/json">__WCTX_RP_DATA_JSON__</script>
<script>
(function() {
  "use strict";
  const DATA = JSON.parse(document.getElementById("rpData").textContent || "{}");
  const pages = Array.isArray(DATA.pages) ? DATA.pages : [];
  const assets = DATA.assets || {};
  const ASSET_RE = /__WCTX_RP_ASSET_([A-Za-z0-9_]+)__/g;

  const pageMap = new Map();
  for (const p of pages) pageMap.set(p.page_idx, p);

  let currentIdx = pages.length ? pages[0].page_idx : -1;
  let zoomMode = "fit"; // "fit" | number
  let historyStack = [];
  let panelStates = {}; // { [pageIdx]: { [slotId]: stateIdx } }
  let currentSvgText = "";
  let currentBlobUrl = "";
  let searchQ = "";

  const elTitle = document.getElementById("appTitle");
  const elVer = document.getElementById("appVer");
  const elCrumb = document.getElementById("pageCrumb");
  const elTree = document.getElementById("tree");
  const elCanvas = document.getElementById("canvasWrap");
  const elStage = document.getElementById("stage");
  const elImg = document.getElementById("pageImg");
  const elHotspots = document.getElementById("hotspotLayer");
  const elZoomLabel = document.getElementById("zoomLabel");
  const elSidebar = document.getElementById("sidebar");
  const elInspector = document.getElementById("inspector");
  const elDp = document.getElementById("dpSection");
  const elAnn = document.getElementById("annSection");
  const elLinks = document.getElementById("linkSection");
  const btnBack = document.getElementById("btnBack");
  const btnPrev = document.getElementById("btnPrev");
  const btnNext = document.getElementById("btnNext");

  elTitle.textContent = DATA.title || "Axure RP 原型";
  elVer.textContent = DATA.axure_version ? ("Axure RP " + DATA.axure_version) : "Axure RP";

  function buildSvgForPage(pg) {
    let svg = String(pg.svg_tmpl || "");
    const pState = panelStates[pg.page_idx] || {};
    if (pg.dp_frags) {
      for (const slotId of Object.keys(pg.dp_frags)) {
        const list = pg.dp_frags[slotId] || [];
        const sel = Math.max(0, Math.min(list.length - 1, Number(pState[slotId] || 0)));
        const frag = String(list[sel] || "");
        svg = svg.replace('<g data-dp-slot="' + slotId + '"></g>', frag);
      }
    }
    svg = svg.replace(ASSET_RE, function(_, aid) {
      return Object.prototype.hasOwnProperty.call(assets, aid) ? assets[aid] : "";
    });
    return svg;
  }

  function applyZoom(pg) {
    const b = pg.bounds || { w: 800, h: 600 };
    const pw = Math.max(100, Number(b.w) || 800);
    const ph = Math.max(100, Number(b.h) || 600);
    let scale = 1;
    if (zoomMode === "fit") {
      const availW = Math.max(240, elCanvas.clientWidth - 44);
      scale = Math.min(1, availW / pw);
      elZoomLabel.textContent = "适应 " + Math.round(scale * 100) + "%";
    } else {
      scale = Math.max(0.1, Math.min(4, Number(zoomMode) || 1));
      elZoomLabel.textContent = Math.round(scale * 100) + "%";
    }
    elStage.style.width = Math.round(pw * scale) + "px";
    elStage.style.height = Math.round(ph * scale) + "px";
  }

  function renderTree() {
    elTree.textContent = "";
    const q = searchQ.trim().toLowerCase();
    function addNode(node, depth) {
      const title = String(node.title || "");
      const hasIdx = typeof node.page_idx === "number" && pageMap.has(node.page_idx);
      const children = Array.isArray(node.children) ? node.children : [];
      if (q) {
        if (hasIdx && title.toLowerCase().includes(q)) {
          makeRow(node, 0);
        }
        for (const ch of children) addNode(ch, 0);
        return;
      }
      makeRow(node, depth);
      for (const ch of children) addNode(ch, depth + 1);
    }
    function makeRow(node, depth) {
      const row = document.createElement("div");
      const hasIdx = typeof node.page_idx === "number" && pageMap.has(node.page_idx);
      row.className = "tree-row" + (hasIdx ? "" : " folder") + (node.page_idx === currentIdx ? " active" : "");
      row.style.paddingLeft = (10 + depth * 14) + "px";
      row.textContent = (hasIdx ? "• " : "▸ ") + String(node.title || "");
      if (hasIdx) {
        row.addEventListener("click", function() { navigateTo(node.page_idx, true); });
      }
      elTree.appendChild(row);
    }
    for (const root of (DATA.sitemap || [])) addNode(root, 0);
  }

  function renderInspector(pg) {
    elDp.textContent = "";
    const dps = pg.dynamic_panels || [];
    if (dps.length) {
      const t = document.createElement("div");
      t.className = "sec-title";
      t.textContent = "动态面板状态 (" + dps.length + ")";
      elDp.appendChild(t);
      const curStateMap = panelStates[pg.page_idx] || {};
      for (const dp of dps) {
        const row = document.createElement("div");
        row.className = "dp-row";
        const lbl = document.createElement("label");
        lbl.className = "dp-label";
        lbl.textContent = dp.name;
        const sel = document.createElement("select");
        sel.className = "dp-select";
        for (const st of dp.states) {
          const opt = document.createElement("option");
          opt.value = String(st.idx);
          opt.textContent = st.name;
          if (Number(curStateMap[dp.slot_id] || 0) === st.idx) opt.selected = true;
          sel.appendChild(opt);
        }
        sel.addEventListener("change", function() {
          if (!panelStates[pg.page_idx]) panelStates[pg.page_idx] = {};
          panelStates[pg.page_idx][dp.slot_id] = Number(sel.value) || 0;
          renderPage(false);
        });
        row.appendChild(lbl);
        row.appendChild(sel);
        elDp.appendChild(row);
      }
    }

    elAnn.textContent = "";
    const annTitle = document.createElement("div");
    annTitle.className = "sec-title";
    annTitle.textContent = "页面批注 (" + ((pg.annotations || []).length) + ")";
    elAnn.appendChild(annTitle);
    if (!(pg.annotations || []).length) {
      const em = document.createElement("div");
      em.className = "empty";
      em.textContent = "当前页面无批注";
      elAnn.appendChild(em);
    } else {
      for (const note of pg.annotations) {
        const card = document.createElement("div");
        card.className = "note-card";
        card.textContent = String(note);
        elAnn.appendChild(card);
      }
    }

    elLinks.textContent = "";
    const lTitle = document.createElement("div");
    lTitle.className = "sec-title";
    lTitle.textContent = "交互跳转 (" + ((pg.links || []).length) + ")";
    elLinks.appendChild(lTitle);
    if (!(pg.links || []).length) {
      const em = document.createElement("div");
      em.className = "empty";
      em.textContent = "当前页面无交互跳转";
      elLinks.appendChild(em);
    } else {
      for (const lk of pg.links) {
        if (lk.kind === "page" && pageMap.has(lk.target_page_idx)) {
          const btn = document.createElement("button");
          btn.className = "link-pill";
          btn.textContent = "→ " + (lk.label || ("页面 " + (lk.target_page_idx + 1)));
          btn.addEventListener("click", function() { navigateTo(lk.target_page_idx, true); });
          elLinks.appendChild(btn);
        } else if (lk.kind === "url" && /^https?:\/\//i.test(lk.url || "")) {
          const a = document.createElement("a");
          a.className = "link-pill";
          a.href = lk.url;
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          a.textContent = "↗ " + (lk.label || lk.url);
          elLinks.appendChild(a);
        }
      }
    }
  }

  function renderHotspots(pg) {
    elHotspots.textContent = "";
    for (const hs of (pg.link_hotspots || [])) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "hotspot";
      btn.style.left = (hs.nx * 100) + "%";
      btn.style.top = (hs.ny * 100) + "%";
      btn.style.width = (hs.nw * 100) + "%";
      btn.style.height = (hs.nh * 100) + "%";
      if (hs.kind === "page" && pageMap.has(hs.target_page_idx)) {
        btn.title = "跳转至：" + (hs.label || "");
        btn.addEventListener("click", function() { navigateTo(hs.target_page_idx, true); });
        elHotspots.appendChild(btn);
      } else if (hs.kind === "url" && /^https?:\/\//i.test(hs.url || "")) {
        btn.title = "打开链接：" + hs.url;
        btn.addEventListener("click", function() { window.open(hs.url, "_blank", "noopener,noreferrer"); });
        elHotspots.appendChild(btn);
      }
    }
  }

  function renderPage(refreshSidebars) {
    const pg = pageMap.get(currentIdx);
    if (!pg) return;
    currentSvgText = buildSvgForPage(pg);
    if (currentBlobUrl) URL.revokeObjectURL(currentBlobUrl);
    currentBlobUrl = URL.createObjectURL(new Blob([currentSvgText], { type: "image/svg+xml;charset=utf-8" }));
    elImg.src = currentBlobUrl;
    elCrumb.textContent = (pg.trail || [pg.title]).join(" / ");
    applyZoom(pg);
    renderHotspots(pg);
    if (refreshSidebars !== false) {
      renderTree();
      renderInspector(pg);
    }
    btnBack.disabled = historyStack.length === 0;
    const pos = pages.findIndex(function(x) { return x.page_idx === currentIdx; });
    btnPrev.disabled = pos <= 0;
    btnNext.disabled = pos < 0 || pos >= pages.length - 1;
  }

  function navigateTo(idx, pushHistory) {
    if (!pageMap.has(idx) || idx === currentIdx) return;
    if (pushHistory) historyStack.push(currentIdx);
    currentIdx = idx;
    renderPage(true);
    elCanvas.scrollTo(0, 0);
  }

  document.getElementById("btnToggleTree").addEventListener("click", function() {
    elSidebar.classList.toggle("hidden");
    const pg = pageMap.get(currentIdx);
    if (pg) applyZoom(pg);
  });
  document.getElementById("btnToggleInsp").addEventListener("click", function() {
    elInspector.classList.toggle("hidden");
    const pg = pageMap.get(currentIdx);
    if (pg) applyZoom(pg);
  });
  btnBack.addEventListener("click", function() {
    if (!historyStack.length) return;
    currentIdx = historyStack.pop();
    renderPage(true);
  });
  btnPrev.addEventListener("click", function() {
    const pos = pages.findIndex(function(x) { return x.page_idx === currentIdx; });
    if (pos > 0) navigateTo(pages[pos - 1].page_idx, true);
  });
  btnNext.addEventListener("click", function() {
    const pos = pages.findIndex(function(x) { return x.page_idx === currentIdx; });
    if (pos >= 0 && pos < pages.length - 1) navigateTo(pages[pos + 1].page_idx, true);
  });
  document.getElementById("btnZoomIn").addEventListener("click", function() {
    const pg = pageMap.get(currentIdx);
    if (!pg) return;
    const cur = zoomMode === "fit" ? Math.min(1, Math.max(240, elCanvas.clientWidth - 44) / Math.max(100, pg.bounds.w)) : zoomMode;
    zoomMode = Math.min(4, cur * 1.25);
    applyZoom(pg);
  });
  document.getElementById("btnZoomOut").addEventListener("click", function() {
    const pg = pageMap.get(currentIdx);
    if (!pg) return;
    const cur = zoomMode === "fit" ? Math.min(1, Math.max(240, elCanvas.clientWidth - 44) / Math.max(100, pg.bounds.w)) : zoomMode;
    zoomMode = Math.max(0.1, cur / 1.25);
    applyZoom(pg);
  });
  document.getElementById("btnFit").addEventListener("click", function() {
    zoomMode = "fit";
    const pg = pageMap.get(currentIdx);
    if (pg) applyZoom(pg);
  });
  document.getElementById("btn100").addEventListener("click", function() {
    zoomMode = 1;
    const pg = pageMap.get(currentIdx);
    if (pg) applyZoom(pg);
  });
  document.getElementById("btnDlSvg").addEventListener("click", function() {
    const pg = pageMap.get(currentIdx);
    if (!pg || !currentSvgText) return;
    const blob = new Blob([currentSvgText], { type: "image/svg+xml;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = String(pg.page_idx + 1).padStart(2, "0") + "-" + String(pg.title || "page").replace(/[\\/:*?"<>|]+/g, "_") + ".svg";
    a.click();
    setTimeout(function() { URL.revokeObjectURL(a.href); }, 1000);
  });
  document.getElementById("treeSearch").addEventListener("input", function(ev) {
    searchQ = ev.target.value || "";
    renderTree();
  });
  window.addEventListener("resize", function() {
    if (zoomMode === "fit") {
      const pg = pageMap.get(currentIdx);
      if (pg) applyZoom(pg);
    }
  });

  renderPage(true);
})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Export helper (used by CLI `wctx rp-export`)
# ---------------------------------------------------------------------------

def _safe_filename(name: str, fallback: str = "page") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", (name or "").strip()).strip(". ")
    return (cleaned[:80] or fallback)


def export_rp_visuals(
    path: Path | str,
    output_path: Path | str,
    *,
    fmt: str = "html",
    page_idx: int | None = None,
) -> dict[str, Any]:
    """Export an `.rp` prototype to interactive HTML, per-page SVG(s), or both."""
    out = Path(output_path)
    mode = fmt.strip().lower()
    if mode not in {"html", "svg", "both"}:
        raise ValueError(f"Unsupported export format: {fmt!r} (expected html, svg, or both)")

    page_filter = {int(page_idx)} if page_idx is not None else None
    ir = extract_rp_visual_ir(path, page_indices=page_filter, include_images=True)
    written: list[str] = []

    if mode == "html":
        target = out if out.suffix.lower() in {".html", ".htm"} else (out / f"{_safe_filename(ir['title'], 'prototype')}.html")
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, render_rp_html(ir))
        written.append(str(target))
    elif mode == "svg":
        if page_idx is not None and out.suffix.lower() == ".svg":
            svg = render_rp_page_svg(ir, int(page_idx))
            out.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(out, svg)
            written.append(str(out))
        else:
            out.mkdir(parents=True, exist_ok=True)
            for pg in ir["pages"]:
                fname = f"{pg['page_idx'] + 1:02d}-{_safe_filename(pg['title'], 'page')}.svg"
                dest = out / fname
                atomic_write_text(dest, render_rp_page_svg(ir, pg["page_idx"]))
                written.append(str(dest))
    else:  # both
        out.mkdir(parents=True, exist_ok=True)
        html_file = out / "index.html"
        atomic_write_text(html_file, render_rp_html(ir))
        written.append(str(html_file))
        pages_dir = out / "pages"
        pages_dir.mkdir(parents=True, exist_ok=True)
        for pg in ir["pages"]:
            fname = f"{pg['page_idx'] + 1:02d}-{_safe_filename(pg['title'], 'page')}.svg"
            dest = pages_dir / fname
            atomic_write_text(dest, render_rp_page_svg(ir, pg["page_idx"]))
            written.append(str(dest))

    return {
        "format": mode,
        "page_count": len(ir["pages"]),
        "total_pages": ir["page_count"],
        "asset_count": len(ir["assets"]),
        "written": written,
        "warnings": ir["warnings"],
    }


# ---------------------------------------------------------------------------
# MCP Visual Helpers (Thumbnail Fallback, Headless Rasterizer, Asset Resolver)
# ---------------------------------------------------------------------------

_RSVG_MAX_SVG_BYTES = 8_500_000  # Avoid libxml2 10 MB single-attribute limit
_RP_ASSET_PAGE_RE = re.compile(r"^(?:page[-_]?)?(\d+)(?:\.(png|svg|html))?$", re.IGNORECASE)
_MACOS_BROWSER_PATHS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)


def extract_rp_page_thumbnail(path: Path | str, page_idx: int) -> tuple[bytes, str] | None:
    """Extract Axure's embedded JPEG thumbnail for ``page_idx`` (0-based), if present."""
    p = Path(path)
    if zipfile.is_zipfile(p) or page_idx < 0:
        return None
    try:
        data, base, manifest = _open_rp_container(p)
        root_node = manifest["root"]
        pkg_offsets, thumb_offsets = _index_manifest_nodes(root_node)
        dd_info = _parse_design_document(data, base, root_node, pkg_offsets)
        ordered = dd_info["ordered_pages"]
        if page_idx >= len(ordered):
            return None
        page_guid = ordered[page_idx][0]
        t_off = thumb_offsets.get(page_guid)
        if t_off is None:
            return None
        _, raw = _read_rp_part(data, base, t_off)
        mime = _detect_image_mime(raw, ".jpg")
        if raw and mime in {"image/jpeg", "image/png", "image/webp"}:
            return raw, mime
        return None
    except (ValueError, OSError, struct.error, KeyError):
        return None


def find_headless_browser() -> str | None:
    """Locate an installed Chromium-family browser for offline SVG->PNG screenshots."""
    for name in ("google-chrome", "chromium", "chromium-browser", "msedge"):
        found = resolve_external_tool(name)
        if found:
            return found
    for cand in _MACOS_BROWSER_PATHS:
        if Path(cand).is_file():
            return cand
    return None


def _run_proc_cancellable(
    cmd: list[str],
    *,
    timeout: float,
    cancel_event: threading.Event | None = None,
) -> tuple[int | None, bool]:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + max(0.5, float(timeout))
    try:
        while True:
            rc = proc.poll()
            if rc is not None:
                return rc, False
            if cancel_event is not None and cancel_event.is_set():
                proc.kill()
                proc.wait(timeout=2.0)
                return None, True
            if time.monotonic() >= deadline:
                proc.kill()
                proc.wait(timeout=2.0)
                return None, False
            time.sleep(0.05)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except Exception:
            pass
        raise


def rasterize_svg_to_png(
    svg_text: str,
    *,
    width: int = 1440,
    view_w: float = 1440.0,
    view_h: float = 900.0,
    timeout: float = 25.0,
    cancel_event: threading.Event | None = None,
) -> tuple[bytes | None, str, bool]:
    """Rasterize an SVG string to PNG bytes via ``rsvg-convert`` or headless Chromium.

    Returns ``(png_bytes_or_none, mode, cancelled)``.
    """
    svg_bytes = svg_text.encode("utf-8")
    eff_w = max(640, min(int(width), 1600))
    eff_h = max(360, min(2400, int(round(eff_w * max(1.0, view_h) / max(1.0, view_w)))))

    rsvg = resolve_external_tool("rsvg-convert")
    browser = find_headless_browser()
    if not rsvg and not browser:
        return None, "", False

    with tempfile.TemporaryDirectory(prefix="wctx-rpvis-") as td:
        td_path = Path(td)
        in_svg = td_path / "in.svg"
        out_png = td_path / "out.png"
        in_svg.write_bytes(svg_bytes)

        if rsvg and len(svg_bytes) < _RSVG_MAX_SVG_BYTES:
            try:
                rc, cancelled = _run_proc_cancellable(
                    [rsvg, "-w", str(eff_w), str(in_svg), "-o", str(out_png)],
                    timeout=timeout,
                    cancel_event=cancel_event,
                )
                if cancelled:
                    return None, "", True
                if rc == 0 and out_png.is_file() and out_png.stat().st_size > 0:
                    return out_png.read_bytes(), "rsvg-convert", False
            except OSError:
                pass

        if browser:
            wrapper = td_path / "view.html"
            wrapper.write_text(
                "<!doctype html><html><head><meta charset='utf-8'>"
                "<style>html,body{margin:0;padding:0;overflow:hidden;background:#fff;}"
                "img{display:block;width:100vw;height:100vh;object-fit:contain;}</style>"
                "</head><body><img src='in.svg' alt=''/></body></html>",
                encoding="utf-8",
            )
            try:
                rc, cancelled = _run_proc_cancellable(
                    [
                        browser,
                        "--headless=new",
                        "--disable-gpu",
                        "--hide-scrollbars",
                        f"--window-size={eff_w},{eff_h}",
                        "--virtual-time-budget=3000",
                        f"--screenshot={out_png}",
                        wrapper.as_uri(),
                    ],
                    timeout=timeout,
                    cancel_event=cancel_event,
                )
                if cancelled:
                    return None, "", True
                if rc == 0 and out_png.is_file() and out_png.stat().st_size > 0:
                    return out_png.read_bytes(), "chrome", False
            except OSError:
                pass

    return None, "", False


def resolve_rp_asset_request(
    meta: dict[str, Any],
    req_asset: str,
) -> tuple[str, int | None, str | None]:
    """Resolve an MCP `asset` parameter against an `.rp` prototype's page list.

    Returns ``(kind, page_idx, error_message)`` where ``kind`` is ``"png"``, ``"svg"``, or ``"html"``.
    ``page_idx`` is 0-based (or ``None`` for full multi-page ``prototype.html``).
    """
    pages = meta.get("pages") or []
    total = len(pages)
    if total == 0:
        return "", None, "No pages found in .rp prototype"

    raw = (req_asset or "").strip()
    if not raw:
        return "png", 0, None

    low = raw.lower()
    if low in {"prototype.html", "html", "all.html", "index.html"}:
        return "html", None, None
    if low == "svg":
        return "svg", 0, None

    m = _RP_ASSET_PAGE_RE.match(raw)
    if m:
        page_no = int(m.group(1))
        ext = (m.group(2) or "png").lower()
        if page_no < 1 or page_no > total:
            return "", None, f"Page {page_no} exceeds prototype page count ({total})"
        return ext, page_no - 1, None

    # Match by page title or trail (with optional .png / .svg / .html suffix)
    kind = "png"
    stem = raw
    m_ext = re.match(r"^(.*)\.(png|svg|html)$", raw, re.IGNORECASE)
    if m_ext:
        stem = m_ext.group(1).strip()
        kind = m_ext.group(2).lower()
    stem_l = stem.lower()
    if stem_l:
        for pg in pages:
            title = str(pg.get("title") or "").strip()
            if title and title.lower() == stem_l:
                return kind, int(pg["page_idx"]), None
        for pg in pages:
            trail_s = " / ".join(str(x) for x in (pg.get("trail") or [])).strip()
            if trail_s and trail_s.lower() == stem_l:
                return kind, int(pg["page_idx"]), None
        for pg in pages:
            title = str(pg.get("title") or "").strip().lower()
            trail_s = " / ".join(str(x) for x in (pg.get("trail") or [])).strip().lower()
            if stem_l in title or stem_l in trail_s:
                return kind, int(pg["page_idx"]), None

    return "", None, (
        f"Visual asset '{raw}' not found (use e.g. 'page-001.png', 'page-001.svg', "
        f"'page-001.html', 'prototype.html', or a page title)"
    )
