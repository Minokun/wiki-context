"""Zero-dependency native extractor for Axure RP (`.rp`) prototype files.

Supports:
- Axure RP 9/10/11 native binary containers (magic `0xAC 0xEF ...`):
  LZ4-block-compressed JSON manifest, gzip/raw binary DOM parts (string table,
  GUID table, object graph), sitemap hierarchy, nested Layer containers,
  DynamicPanel states, widget rich text & tooltips, annotations, interaction
  link targets, and masters.
- Legacy Axure RP 7/8 ZIP containers (fallback XML text extraction).
"""

from __future__ import annotations

import gzip
import io
import json
import re
import struct
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

MAX_RP_PART_BYTES = 64 * 1024 * 1024  # 64 MiB guard for decompressed manifest/parts
MAX_RP_PARTS = 4096
MAX_DIAGRAM_DEPTH = 32
_GZIP_MAGIC = b"\x1f\x8b"
_BDOM_MAGIC = b"\x1b\x00\x00\x00"
_AXURE_CONTAINER_PREFIX = b"\xac\xef"
_XML_VERSION_RE = re.compile(r"<Version>\s*([^<\s]+)\s*</Version>", re.IGNORECASE)
_UUID_LIKE_RE = re.compile(
    r"^[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}$",
    re.IGNORECASE,
)
_BOILERPLATE_STRS = frozenset({
    "Default", "Props", "Info", "Styles", "StyleCache", "LibraryId", "LibraryName",
    "DOAName", "Value", "Name", "Id", "MyPageStyle", "PageFragment", "StaticFields",
    "OwnerId", "AdaptiveStyles", "AdaptiveViewSet", "AdaptiveViewSetId",
    "AdaptiveViewMatchInfos", "Sample UI Patterns", "State1", "状态1",
})
_CLEAN_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_WHITESPACE_RE = re.compile(r"\s+")


def _clean_str(val: str) -> str:
    return _CLEAN_CTRL_RE.sub("", val or "").replace("\r\n", "\n").replace("\r", "\n")


def _effective_chars(text: str) -> int:
    return len(_WHITESPACE_RE.sub("", text or ""))


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    """Decode unsigned LEB128 varint with bounds checks."""
    val = 0
    shift = 0
    n = len(buf)
    while True:
        if pos >= n or shift > 63:
            raise ValueError("Truncated or overflowed varint in .rp header")
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7


def _lz4_block_decompress(
    src: bytes,
    *,
    expected_size: int | None = None,
    max_output_bytes: int = MAX_RP_PART_BYTES,
) -> bytes:
    """Pure-Python LZ4 raw block decoder with strict bounds and size caps."""
    if expected_size is not None and expected_size > max_output_bytes:
        raise ValueError(f"LZ4 declared output size {expected_size} exceeds limit {max_output_bytes}")

    out = bytearray()
    i = 0
    n = len(src)
    while i < n:
        token = src[i]
        i += 1
        lit_len = token >> 4
        if lit_len == 15:
            while True:
                if i >= n:
                    raise ValueError("Truncated LZ4 literal length")
                b = src[i]
                i += 1
                lit_len += b
                if b != 255:
                    break
        if i + lit_len > n:
            raise ValueError("Truncated LZ4 literal payload")
        if len(out) + lit_len > max_output_bytes:
            raise ValueError("LZ4 decompressed output exceeded safety limit")
        out.extend(src[i : i + lit_len])
        i += lit_len
        if i >= n:
            break

        if i + 2 > n:
            raise ValueError("Truncated LZ4 match offset")
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        if offset == 0 or offset > len(out):
            raise ValueError(f"Invalid LZ4 match offset {offset} at output length {len(out)}")

        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while True:
                if i >= n:
                    raise ValueError("Truncated LZ4 match length")
                b = src[i]
                i += 1
                match_len += b
                if b != 255:
                    break
        if len(out) + match_len > max_output_bytes:
            raise ValueError("LZ4 decompressed output exceeded safety limit")
        start = len(out) - offset
        for k in range(match_len):
            out.append(out[start + k])

    if expected_size is not None and len(out) != expected_size:
        raise ValueError(f"LZ4 output size mismatch: got {len(out)}, expected {expected_size}")
    return bytes(out)


def _read_rp_part(
    data: bytes,
    base: int,
    offset: int,
    *,
    max_bytes: int = MAX_RP_PART_BYTES,
) -> tuple[int, bytes]:
    """Read and decompress one part record at ``base + offset``."""
    p = base + offset
    if offset < 0 or p + 8 > len(data):
        raise ValueError(f"Part offset {offset} out of bounds")
    ptype, plen = struct.unpack_from("<II", data, p)
    end = p + 8 + plen
    if end > len(data):
        raise ValueError(f"Part payload at offset {offset} truncated ({plen} bytes)")
    payload = data[p + 8 : end]
    if payload[:2] == _GZIP_MAGIC:
        with gzip.GzipFile(fileobj=io.BytesIO(payload), mode="rb") as gf:
            raw = gf.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError(f"Decompressed part at offset {offset} exceeds {max_bytes} bytes")
        return ptype, raw
    if len(payload) > max_bytes:
        raise ValueError(f"Raw part at offset {offset} exceeds {max_bytes} bytes")
    return ptype, payload


def _read_bdom_string_table(raw: bytes) -> tuple[list[str], int]:
    """Read header + section 31 UTF-8 string table from a binary DOM stream."""
    if len(raw) < 32 or raw[:4] != _BDOM_MAGIC:
        raise ValueError("Not an Axure binary DOM stream")
    off = 24
    tag = struct.unpack_from("<I", raw, off)[0]
    if tag != 31:
        raise ValueError(f"Expected string table tag 31 at {off}, got {tag}")
    cnt = struct.unpack_from("<I", raw, off + 4)[0]
    off += 8
    strs: list[str] = []
    n = len(raw)
    for _ in range(cnt):
        if off + 4 > n:
            raise ValueError("Truncated string length in bdom string table")
        slen = struct.unpack_from("<I", raw, off)[0]
        off += 4
        if off + slen > n:
            raise ValueError("Truncated string payload in bdom string table")
        strs.append(raw[off : off + slen].decode("utf-8", errors="replace"))
        off += slen
    return strs, off


def _parse_bdom(
    raw: bytes,
    *,
    keep_bytes: bool = False,
) -> tuple[str | None, dict[str, dict[str, Any]]]:
    """Parse an Axure RP 9/10/11 binary DOM stream into ``(root_guid, objects_by_guid)``.

    When ``keep_bytes=True``, tag-4 byte blobs are returned as ``("$bytes", raw_bytes)``
    instead of ``("$bytes", byte_length)`` so visual renderers can extract embedded images.
    """
    if len(raw) < 28 or raw[:4] != _BDOM_MAGIC:
        raise ValueError("Not an Axure binary DOM stream")

    off = 24
    n = len(raw)
    strs: list[str] = []
    guids: list[str] = []
    while off + 4 <= n:
        tag = struct.unpack_from("<I", raw, off)[0]
        if tag == 31:
            if off + 8 > n:
                raise ValueError("Truncated bdom string table header")
            cnt = struct.unpack_from("<I", raw, off + 4)[0]
            off += 8
            for _ in range(cnt):
                if off + 4 > n:
                    raise ValueError("Truncated bdom string length")
                slen = struct.unpack_from("<I", raw, off)[0]
                off += 4
                if off + slen > n:
                    raise ValueError("Truncated bdom string bytes")
                strs.append(raw[off : off + slen].decode("utf-8", errors="replace"))
                off += slen
        elif tag == 30:
            if off + 8 > n:
                raise ValueError("Truncated bdom GUID table header")
            cnt = struct.unpack_from("<I", raw, off + 4)[0]
            off += 8
            end = off + cnt * 16
            if end > n:
                raise ValueError("Truncated bdom GUID table")
            for _ in range(cnt):
                guids.append(uuid.UUID(bytes_le=raw[off : off + 16]).hex)
                off += 16
        elif tag == 26:
            off += 4
            break
        else:
            raise ValueError(f"Unknown bdom header section tag {tag} at {off}")

    s_len = len(strs)
    g_len = len(guids)

    def get_str(idx: int) -> str:
        return strs[idx - 1] if 1 <= idx <= s_len else ""

    def get_guid(idx: int) -> str:
        return guids[idx - 1] if 1 <= idx <= g_len else ""

    def read_val(o: int) -> tuple[Any, int]:
        if o + 4 > n:
            raise ValueError("Truncated bdom value tag")
        vt = struct.unpack_from("<I", raw, o)[0]
        o += 4
        if vt == 1:  # map / pair list
            if o + 4 > n:
                raise ValueError("Truncated bdom map length")
            cnt = struct.unpack_from("<I", raw, o)[0]
            o += 4
            items: list[tuple[Any, Any]] = []
            for _ in range(cnt):
                k, o = read_val(o)
                v, o = read_val(o)
                items.append((k, v))
            return items, o
        if vt == 2:  # list
            if o + 4 > n:
                raise ValueError("Truncated bdom list length")
            cnt = struct.unpack_from("<I", raw, o)[0]
            o += 4
            arr: list[Any] = []
            for _ in range(cnt):
                v, o = read_val(o)
                arr.append(v)
            return arr, o
        if vt == 3:  # object ref (guid idx)
            if o + 4 > n:
                raise ValueError("Truncated bdom object ref")
            idx = struct.unpack_from("<I", raw, o)[0]
            return ("$ref", get_guid(idx)), o + 4
        if vt == 4:  # byte blob
            if o + 4 > n:
                raise ValueError("Truncated bdom blob length")
            blen = struct.unpack_from("<I", raw, o)[0]
            if o + 4 + blen > n:
                raise ValueError("Truncated bdom blob payload")
            payload = raw[o + 4 : o + 4 + blen] if keep_bytes else blen
            return ("$bytes", payload), o + 4 + blen
        if vt == 5:  # int32
            if o + 4 > n:
                raise ValueError("Truncated bdom int32")
            return struct.unpack_from("<i", raw, o)[0], o + 4
        if vt == 6:  # float64
            if o + 8 > n:
                raise ValueError("Truncated bdom float64")
            return struct.unpack_from("<d", raw, o)[0], o + 8
        if vt == 8:  # string ref
            if o + 4 > n:
                raise ValueError("Truncated bdom string ref")
            return get_str(struct.unpack_from("<I", raw, o)[0]), o + 4
        if vt == 16:  # pair (uint32, guid_or_int)
            if o + 8 > n:
                raise ValueError("Truncated bdom tag-16 pair")
            a, b = struct.unpack_from("<II", raw, o)
            return (a, get_guid(b) if 1 <= b <= g_len else b), o + 8
        if vt == 17:  # guid
            if o + 4 > n:
                raise ValueError("Truncated bdom guid")
            return get_guid(struct.unpack_from("<I", raw, o)[0]), o + 4
        if vt == 19:  # pair (str, guid)
            if o + 8 > n:
                raise ValueError("Truncated bdom tag-19 pair")
            sidx, gidx = struct.unpack_from("<II", raw, o)
            return (get_str(sidx), get_guid(gidx)), o + 8
        if vt == 22:  # secondary guid ref
            if o + 4 > n:
                raise ValueError("Truncated bdom tag-22 ref")
            idx = struct.unpack_from("<I", raw, o)[0]
            return ("$ref22", get_guid(idx) if 1 <= idx <= g_len else idx), o + 4
        if vt == 25:  # bool (1 byte)
            if o + 1 > n:
                raise ValueError("Truncated bdom bool")
            return raw[o] != 0, o + 1
        if vt == 29:  # int64
            if o + 8 > n:
                raise ValueError("Truncated bdom int64")
            return struct.unpack_from("<q", raw, o)[0], o + 8
        raise ValueError(f"Unknown bdom value tag {vt} at {o - 4}")

    root_guid: str | None = None
    objs: dict[str, dict[str, Any]] = {}
    while off + 4 <= n:
        rec = struct.unpack_from("<I", raw, off)[0]
        off += 4
        if rec == 28:
            break
        if rec == 15:
            if off + 4 > n:
                raise ValueError("Truncated bdom root record")
            root_guid = get_guid(struct.unpack_from("<I", raw, off)[0])
            off += 4
        elif rec == 18:
            if off + 4 > n:
                raise ValueError("Truncated bdom meta record")
            off += 4
        elif rec == 9:
            if off + 16 > n:
                raise ValueError("Truncated bdom object header")
            gi, ti, _flg, pc = struct.unpack_from("<4I", raw, off)
            off += 16
            gid = get_guid(gi)
            obj: dict[str, Any] = {"$type": get_str(ti), "$id": gid}
            for _ in range(pc):
                k, off = read_val(off)
                v, off = read_val(off)
                obj[str(k)] = v
            objs[gid] = obj
        else:
            raise ValueError(f"Unknown bdom record tag {rec} at {off - 4}")
    return root_guid, objs


def _fallback_strings_from_bdom(raw: bytes) -> list[str]:
    """Best-effort human-readable strings from a part's section 31 when graph parse fails."""
    try:
        strs, _ = _read_bdom_string_table(raw)
    except (ValueError, struct.error):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for s in strs:
        txt = _clean_str(s).strip()
        if not txt or txt in seen or txt in _BOILERPLATE_STRS:
            continue
        if txt.startswith("Axure:") or _UUID_LIKE_RE.match(txt):
            continue
        if txt.isascii() and (len(txt) <= 2 or "-" in txt and txt.islower()):
            continue
        seen.add(txt)
        out.append(txt)
    return out


def _pairs_to_dict(pairs: Any) -> dict[str, Any]:
    if not isinstance(pairs, list):
        return {}
    out: dict[str, Any] = {}
    for item in pairs:
        if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], str):
            out[item[0]] = item[1]
    return out


def _extract_richtext(rtb: Any) -> str:
    """Extract plain text lines from an Axure `rich-text-block` / `attributed-string`."""
    if isinstance(rtb, str):
        return _clean_str(rtb).strip()
    d = _pairs_to_dict(rtb)
    attr = _pairs_to_dict(d.get("attributed-string")) or d
    paras = attr.get("Paragraphs") or []
    out_lines: list[str] = []
    for p in paras:
        pd = _pairs_to_dict(p)
        runs: list[str] = []
        for inl in pd.get("Inlines") or []:
            idict = _pairs_to_dict(inl)
            t = idict.get("Text")
            if isinstance(t, str) and t:
                runs.append(_clean_str(t))
        line = "".join(runs).strip()
        if line:
            out_lines.append(line)
    return "\n".join(out_lines)


def _get_widget_xy(obj: dict[str, Any], objs: dict[str, dict[str, Any]]) -> tuple[float, float]:
    st_ref = obj.get("MyStyle")
    if isinstance(st_ref, tuple) and len(st_ref) == 2 and st_ref[0] == "$ref":
        st = objs.get(st_ref[1]) or {}
        for prop in st.get("PropList") or []:
            pd = _pairs_to_dict(prop)
            val = pd.get("Value")
            if isinstance(val, list):
                vd = _pairs_to_dict(val)
                if "X" in vd and "Y" in vd:
                    try:
                        return float(vd["X"]), float(vd["Y"])
                    except (TypeError, ValueError):
                        return 0.0, 0.0
    return 0.0, 0.0


def _collect_annotations(objs: dict[str, dict[str, Any]]) -> list[str]:
    notes: list[str] = []
    seen: set[str] = set()
    for o in objs.values():
        if o.get("$type") != "Axure:Annotation":
            continue
        vals = o.get("property-name-id-to-value") or []
        names = _pairs_to_dict(o.get("property-name-id-to-name-text"))
        if not isinstance(vals, list):
            continue
        for entry in vals:
            if not (isinstance(entry, tuple) and len(entry) == 2):
                continue
            key, raw_val = entry
            label = _clean_str(str(names.get(key) or "")).strip()
            text = _extract_richtext(raw_val)
            if not text:
                continue
            formatted = f"{label}：{text}" if label else text
            formatted = " / ".join(ln.strip() for ln in formatted.splitlines() if ln.strip())
            if formatted and formatted not in seen:
                seen.add(formatted)
                notes.append(formatted)
    return notes


def _collect_links(objs: dict[str, dict[str, Any]], pkg_names: dict[str, str]) -> list[str]:
    links: list[str] = []
    seen: set[str] = set()
    for o in objs.values():
        if o.get("$type") != "Axure:InteractionLinkWindowAction":
            continue
        tref = o.get("target")
        if not (isinstance(tref, tuple) and len(tref) == 2 and tref[0] == "$ref"):
            continue
        target = objs.get(tref[1]) or {}
        label = ""
        tpid = target.get("target-page-id")
        if isinstance(tpid, tuple) and len(tpid) == 2 and isinstance(tpid[1], str):
            label = pkg_names.get(tpid[1], "").strip()
        if not label:
            lref = target.get("target-literal")
            if isinstance(lref, tuple) and len(lref) == 2 and lref[0] == "$ref":
                lit = objs.get(lref[1]) or {}
                if lit.get("$type") == "Axure:Expr:StringLiteral" and isinstance(lit.get("value"), str):
                    label = _clean_str(lit["value"]).strip()
        if label and label not in seen:
            seen.add(label)
            links.append(label)
    return links


def _extract_diagram_content(
    objs: dict[str, dict[str, Any]],
    diag_ref: Any,
    pkg_names: dict[str, str],
) -> tuple[list[str], list[tuple[str, list[str]]], list[str], list[str]]:
    """Extract ``(visual_rows, dynamic_panels, annotations, links)`` from a diagram."""
    if not (isinstance(diag_ref, tuple) and len(diag_ref) == 2 and diag_ref[0] == "$ref"):
        return [], [], _collect_annotations(objs), _collect_links(objs, pkg_names)
    diag = objs.get(diag_ref[1]) or {}
    items: list[tuple[float, float, str]] = []
    panels: list[tuple[str, list[str]]] = []
    visited_objs: set[str] = set()

    def _visit_obj_refs(refs: Any, depth: int) -> None:
        if depth > MAX_DIAGRAM_DEPTH or not isinstance(refs, list):
            return
        for ref in refs:
            if not (isinstance(ref, tuple) and len(ref) == 2 and ref[0] == "$ref"):
                continue
            oid = ref[1]
            if not oid or oid in visited_objs:
                continue
            visited_objs.add(oid)
            o = objs.get(oid)
            if not o:
                continue
            ot = o.get("$type", "")
            if ot == "Axure:DiagramObject:DynamicPanel":
                nb = _pairs_to_dict(o.get("name-block"))
                pname = _clean_str(str(nb.get("text") or "")).strip()
                pstates = [
                    pid
                    for item in (o.get("panel-diagrams") or [])
                    if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], str)
                    for pid in (item[1],)
                ]
                if pstates:
                    panels.append((pname, pstates))
                continue

            child_refs = o.get("DiagramObjects")
            if isinstance(child_refs, list) and child_refs:
                _visit_obj_refs(child_refs, depth + 1)
            cell_refs = o.get("Cells")
            if isinstance(cell_refs, list) and cell_refs:
                _visit_obj_refs(cell_refs, depth + 1)

            if ot == "Axure:DiagramObject:Layer":
                continue

            txt = ""
            if "RichTextBlock" in o:
                txt = _extract_richtext(o["RichTextBlock"])
            if not txt and isinstance(o.get("Text"), str):
                txt = _clean_str(o["Text"]).strip()
            if not txt and isinstance(o.get("PlaceholderText"), str):
                txt = _clean_str(o["PlaceholderText"]).strip()
            tip = _clean_str(str(o.get("tooltip") or "")).strip()
            if txt:
                if tip and tip != txt:
                    txt = f"{txt} ({tip})"
                x, y = _get_widget_xy(o, objs)
                items.append((y, x, txt))
            elif tip:
                x, y = _get_widget_xy(o, objs)
                items.append((y, x, tip))

    _visit_obj_refs(diag.get("diagram-objects") or [], 0)

    items.sort(key=lambda t: (round(t[0] / 12.0), t[1]))
    rows: list[list[tuple[float, str]]] = []
    cur_y: float | None = None
    cur_row: list[tuple[float, str]] = []
    for y, x, txt in items:
        if cur_y is None or abs(y - cur_y) > 14.0:
            if cur_row:
                rows.append(cur_row)
            cur_y = y
            cur_row = [(x, txt)]
        else:
            cur_row.append((x, txt))
    if cur_row:
        rows.append(cur_row)

    lines: list[str] = []
    seen_lines: set[str] = set()
    for row in rows:
        row.sort(key=lambda t: t[0])
        joined = " | ".join(
            " / ".join(seg.strip() for seg in txt.splitlines() if seg.strip())
            for _, txt in row
        )
        if joined and joined not in seen_lines:
            seen_lines.add(joined)
            lines.append(joined)

    annotations = _collect_annotations(objs)
    links = _collect_links(objs, pkg_names)
    return lines, panels, annotations, links


def _walk_tree_map(
    dd_objs: dict[str, dict[str, Any]],
    map_ref: Any,
    pkg_names: dict[str, str],
) -> tuple[list[tuple[str, list[str]]], list[str]]:
    """Walk `Axure:SiteTreeMap` or `Axure:MasterTreeMap` into ordered ``(pkg_guid, trail)`` entries."""
    if not (isinstance(map_ref, tuple) and len(map_ref) == 2 and map_ref[0] == "$ref"):
        return [], []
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
    if not (isinstance(tree_ref, tuple) and len(tree_ref) == 2 and tree_ref[0] == "$ref"):
        return [], []
    tree = dd_objs.get(tree_ref[1]) or {}

    ordered: list[tuple[str, list[str]]] = []
    tree_lines: list[str] = []
    visited: set[str] = set()

    def _visit(nid: str, trail: list[str], depth: int) -> None:
        if not nid or nid in visited or depth > MAX_DIAGRAM_DEPTH:
            return
        visited.add(nid)
        node = dd_objs.get(nid) or {}
        pid = node_to_pkg.get(nid, "")
        name = pkg_names.get(pid, "").strip() if pid else ""
        next_trail = trail + ([name] if name else [])
        if pid:
            label = name or pid[:8]
            tree_lines.append(f"{'  ' * depth}- {label}")
            ordered.append((pid, next_trail if next_trail else [label]))
        for ch_ref in node.get("children") or []:
            if isinstance(ch_ref, tuple) and len(ch_ref) == 2 and ch_ref[0] == "$ref":
                _visit(str(ch_ref[1]), next_trail, depth + 1)

    for ch_ref in tree.get("children") or []:
        if isinstance(ch_ref, tuple) and len(ch_ref) == 2 and ch_ref[0] == "$ref":
            _visit(str(ch_ref[1]), [], 0)
    return ordered, tree_lines


def _extract_zip_rp(path: Path) -> Any:
    """Fallback extraction for legacy Axure RP 7/8 ZIP-based `.rp` files."""
    from .extract import ExtractedDocument, MAX_ARCHIVE_MEMBER_BYTES

    warnings: list[str] = []
    pages: list[dict[str, Any]] = []
    sections: list[str] = []

    try:
        with zipfile.ZipFile(path, "r") as zf:
            xml_names = sorted(
                name for name in zf.namelist()
                if name.lower().endswith(".xml") and not name.startswith("__MACOSX/")
            )
            for name in xml_names[:200]:
                info = zf.getinfo(name)
                if info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
                    warnings.append(f"Skipped oversized ZIP member {name}")
                    continue
                raw = zf.read(name)
                try:
                    root = ET.fromstring(raw)
                except ET.ParseError:
                    continue
                texts: list[str] = []
                seen: set[str] = set()
                for elem in root.iter():
                    txt = _clean_str(elem.text or "").strip()
                    if txt and txt not in seen and not _UUID_LIKE_RE.match(txt):
                        if txt.isascii() and len(txt) <= 1:
                            continue
                        seen.add(txt)
                        texts.append(txt)
                if not texts:
                    continue
                label = Path(name).stem
                body = "\n".join(texts)
                idx = len(pages)
                pages.append({
                    "page_num": idx,
                    "page_label": label,
                    "blocks": [{"type": "Text", "content": body, "format": "markdown"}],
                })
                sections.append(f"## {label}\n\n{body}")
    except (OSError, zipfile.BadZipFile, ValueError) as exc:
        return ExtractedDocument(
            method="axure-rp-zip",
            markdown="",
            pages=[],
            page_count=0,
            warnings=[f"Failed to read legacy ZIP .rp file: {exc}"],
            usable=False,
        )

    markdown = f"# {path.stem}（Axure RP 原型）\n\n" + "\n\n".join(sections) + "\n" if sections else ""
    total_chars = _effective_chars(markdown)
    return ExtractedDocument(
        method="axure-rp-zip",
        markdown=markdown,
        pages=pages,
        page_count=len(pages),
        warnings=warnings,
        metadata={"container": "zip"},
        text_char_count=total_chars,
        usable=total_chars >= 20,
    )


def _open_rp_container(path: Path) -> tuple[bytes, int, dict[str, Any]]:
    """Open an Axure RP 9/10/11 binary container and return ``(data, parts_base, manifest)``."""
    data = path.read_bytes()
    if len(data) < 9 or data[:2] != _AXURE_CONTAINER_PREFIX:
        raise ValueError("Unrecognized .rp container header (expected Axure RP 9/10/11 binary or legacy ZIP)")
    manifest_len = struct.unpack_from("<I", data, 4)[0]
    if manifest_len <= 0 or 8 + manifest_len > len(data):
        raise ValueError(f"Invalid manifest length {manifest_len}")
    pos = 8
    flag = data[pos]
    pos += 1
    if flag == 1:
        uncomp_len, pos = _read_varint(data, pos)
        comp_len, pos = _read_varint(data, pos)
        if pos + comp_len > 8 + manifest_len:
            raise ValueError("Compressed manifest exceeds declared manifest region")
        manifest_raw = _lz4_block_decompress(
            data[pos : pos + comp_len],
            expected_size=uncomp_len,
        )
    elif flag == 0:
        manifest_raw = data[pos : 8 + manifest_len]
    else:
        raise ValueError(f"Unsupported manifest compression flag {flag}")
    manifest = json.loads(manifest_raw.decode("utf-8"))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("root"), dict):
        raise ValueError("Invalid .rp manifest JSON structure")
    return data, 8 + manifest_len, manifest


def extract_axure_rp(path: Path | str) -> Any:
    """Extract structured Markdown pages from an Axure RP `.rp` prototype file."""
    from .extract import ExtractedDocument

    p = Path(path)
    if zipfile.is_zipfile(p):
        return _extract_zip_rp(p)

    warnings: list[str] = []
    try:
        data, base, manifest = _open_rp_container(p)
    except OSError as exc:
        return ExtractedDocument(
            method="axure-rp",
            markdown="",
            pages=[],
            page_count=0,
            warnings=[f"Failed to read .rp file: {exc}"],
            usable=False,
        )
    except (ValueError, struct.error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        msg = str(exc) if "Unrecognized .rp container header" in str(exc) else f"Failed to decode .rp manifest: {exc}"
        return ExtractedDocument(
            method="axure-rp",
            markdown="",
            pages=[],
            page_count=0,
            warnings=[msg],
            usable=False,
        )

    root_node = manifest["root"]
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

    pkg_offsets: dict[str, int] = {}

    def _index_packages(node: dict[str, Any], cid: str | None = None) -> None:
        if len(pkg_offsets) >= MAX_RP_PARTS:
            return
        parts = node.get("parts") or {}
        if cid and isinstance(parts.get("package"), int):
            pkg_offsets[cid] = int(parts["package"])
        for ch_id, ch_node in (node.get("children") or {}).items():
            if isinstance(ch_node, dict):
                _index_packages(ch_node, str(ch_id))

    _index_packages(root_node)

    dd_off = root_parts.get("DesignDocument")
    if not isinstance(dd_off, int):
        return ExtractedDocument(
            method="axure-rp",
            markdown="",
            pages=[],
            page_count=0,
            warnings=["Missing DesignDocument part in .rp manifest"],
            usable=False,
        )

    pkg_names: dict[str, str] = {}
    pkg_types: dict[str, str] = {}
    ordered_pages: list[tuple[str, list[str]]] = []
    sitemap_lines: list[str] = []
    ordered_masters: list[tuple[str, list[str]]] = []

    try:
        _, dd_raw = _read_rp_part(data, base, dd_off)
        dd_rg, dd_objs = _parse_bdom(dd_raw)
        doc = dd_objs.get(dd_rg or "") or {}
        for ref in doc.get("PackageInfos") or []:
            if not (isinstance(ref, tuple) and len(ref) == 2 and ref[0] == "$ref"):
                continue
            info = dd_objs.get(ref[1]) or {}
            pid_pair = info.get("package-id")
            if isinstance(pid_pair, tuple) and len(pid_pair) == 2:
                ptype_s, pguid = str(pid_pair[0]), str(pid_pair[1])
                pkg_types[pguid] = ptype_s
                pkg_names[pguid] = _clean_str(str(info.get("package-name") or "")).strip()

        ordered_pages, sitemap_lines = _walk_tree_map(dd_objs, doc.get("sitemap"), pkg_names)
        seen_pages = {pid for pid, _ in ordered_pages}
        for pguid, ptype_s in pkg_types.items():
            if ptype_s == "Axure:Page" and pguid not in seen_pages and pguid in pkg_offsets:
                name = pkg_names.get(pguid, "") or pguid[:8]
                ordered_pages.append((pguid, [name]))
                sitemap_lines.append(f"- {name}")

        ordered_masters, _ = _walk_tree_map(dd_objs, doc.get("mastermap"), pkg_names)
        seen_masters = {pid for pid, _ in ordered_masters}
        for pguid, ptype_s in pkg_types.items():
            if ptype_s == "Axure:Master" and pguid not in seen_masters and pguid in pkg_offsets:
                name = pkg_names.get(pguid, "") or pguid[:8]
                ordered_masters.append((pguid, [name]))
    except (ValueError, struct.error, OSError) as exc:
        warnings.append(f"DesignDocument parse failed ({exc}); falling back to raw package scan")
        for pguid in pkg_offsets:
            ordered_pages.append((pguid, [pguid[:8]]))

    def _render_package_body(pkg_guid: str) -> str:
        poff = pkg_offsets.get(pkg_guid)
        if poff is None:
            return ""
        try:
            _, praw = _read_rp_part(data, base, poff)
        except (ValueError, OSError, struct.error) as exc:
            warnings.append(f"Skipped unreadable package {pkg_guid[:8]}: {exc}")
            return ""
        if praw[:4] != _BDOM_MAGIC:
            return ""
        try:
            prg, pobjs = _parse_bdom(praw)
        except (ValueError, struct.error) as exc:
            warnings.append(f"Fallback string extraction on package {pkg_guid[:8]}: {exc}")
            fallback_lines = _fallback_strings_from_bdom(praw)
            return "\n".join(fallback_lines)

        root_obj = pobjs.get(prg or "") or {}
        lines, panels, annotations, links = _extract_diagram_content(
            pobjs, root_obj.get("diagram"), pkg_names
        )
        chunks: list[str] = []
        if lines:
            chunks.append("\n".join(lines))
        if annotations:
            chunks.append("**批注说明**\n" + "\n".join(f"- {a}" for a in annotations))
        if links:
            chunks.append(f"交互跳转：{'、'.join(links)}")

        visited_states: set[str] = set()
        seen_panel_sigs: set[str] = set()

        def _expand_panels(plist: list[tuple[str, list[str]]], depth: int) -> None:
            if depth > MAX_DIAGRAM_DEPTH:
                return
            for pname, sids in plist:
                for sid in sids:
                    if sid in visited_states or sid not in pkg_offsets:
                        continue
                    visited_states.add(sid)
                    try:
                        _, sraw = _read_rp_part(data, base, pkg_offsets[sid])
                    except (ValueError, OSError, struct.error):
                        continue
                    if sraw[:4] != _BDOM_MAGIC:
                        continue
                    try:
                        srg, sobjs = _parse_bdom(sraw)
                    except (ValueError, struct.error):
                        fb = _fallback_strings_from_bdom(sraw)
                        if fb:
                            sig = json.dumps({"fb": fb}, ensure_ascii=False, sort_keys=True)
                            if sig not in seen_panel_sigs:
                                seen_panel_sigs.add(sig)
                                lbl = pname or sid[:8]
                                chunks.append(f"### 动态面板：{lbl}\n\n" + "\n".join(fb))
                        continue
                    sroot = sobjs.get(srg or "") or {}
                    sdiag_ref = sroot.get("diagram")
                    sdiag = sobjs.get(sdiag_ref[1]) if (isinstance(sdiag_ref, tuple) and len(sdiag_ref) == 2 and sdiag_ref[0] == "$ref") else {}
                    sname = _clean_str(str((sdiag or {}).get("Name") or "")).strip()
                    slines, sub_panels, sann, slinks = _extract_diagram_content(sobjs, sdiag_ref, pkg_names)
                    if slines or sann or slinks:
                        sig = json.dumps(
                            {"lines": slines, "ann": sann, "links": slinks},
                            ensure_ascii=False,
                            sort_keys=True,
                        )
                        if sig not in seen_panel_sigs:
                            seen_panel_sigs.add(sig)
                            label = f"{pname} / {sname}" if (pname and sname and pname != sname) else (pname or sname or sid[:8])
                            sub_parts: list[str] = [f"### 动态面板：{label}"]
                            if slines:
                                sub_parts.append("\n".join(slines))
                            if sann:
                                sub_parts.append("**批注说明**\n" + "\n".join(f"- {a}" for a in sann))
                            if slinks:
                                sub_parts.append(f"交互跳转：{'、'.join(slinks)}")
                            chunks.append("\n\n".join(sub_parts))
                    if sub_panels:
                        _expand_panels(sub_panels, depth + 1)

        if panels:
            _expand_panels(panels, 0)
        return "\n\n".join(chunks).strip()

    md_parts: list[str] = [f"# {p.stem}（Axure RP 原型）"]
    if axure_version:
        md_parts.append(f"> 格式：Axure RP {axure_version}，共 {len(ordered_pages)} 个页面。")
    md_parts.append("> 视觉查看与导出：可调用 `wiki_inspect_visual` / `kb_inspect_visual`（`asset=\"page-001.png\"` 看图，或 `page-001.svg` / `prototype.html` 获取矢量图或离线交互 HTML），也可在控制台原文查看页打开原型图或执行 `wctx rp-export`。")
    if sitemap_lines:
        md_parts.append("## 页面结构（Sitemap）\n\n" + "\n".join(sitemap_lines))

    pages: list[dict[str, Any]] = []
    for i, (pid, trail) in enumerate(ordered_pages, start=1):
        title = " / ".join(trail)
        body = _render_package_body(pid)
        section_md = f"## 页面 {i}：{title}\n\n{body}" if body else f"## 页面 {i}：{title}\n\n*（无文本内容）*"
        md_parts.append(section_md)
        pages.append({
            "page_num": len(pages),
            "page_label": title,
            "blocks": [{"type": "Text", "content": body, "format": "markdown"}] if body else [],
        })

    master_sections: list[str] = []
    for mid, trail in ordered_masters:
        mbody = _render_package_body(mid)
        if not mbody:
            continue
        mtitle = " / ".join(trail)
        master_sections.append(f"### 母版：{mtitle}\n\n{mbody}")
        pages.append({
            "page_num": len(pages),
            "page_label": f"母版：{mtitle}",
            "blocks": [{"type": "Text", "content": mbody, "format": "markdown"}],
        })
    if master_sections:
        md_parts.append("## 母版组件\n\n" + "\n\n".join(master_sections))

    markdown = "\n\n".join(md_parts).strip() + "\n"
    total_chars = _effective_chars(markdown)
    return ExtractedDocument(
        method="axure-rp",
        markdown=markdown,
        pages=pages,
        page_count=len(pages),
        warnings=warnings,
        metadata={
            "axure_version": axure_version,
            "sitemap_pages": len(ordered_pages),
            "masters": len(master_sections),
        },
        text_char_count=total_chars,
        usable=total_chars >= 20,
    )
