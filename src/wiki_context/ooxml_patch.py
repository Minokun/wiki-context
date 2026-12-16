"""Thread-safe lossless OOXML partial patch engine (pure Python stdlib).

Key guarantees:
- **Thread-safe lossless XML serialization**: NEVER calls global
  ``ET.register_namespace()`` or ``ET.tostring()``. Captures per-document
  namespace prefix mappings via local ``ET.iterparse(..., events=("start", "start-ns"))``,
  explicitly maps ``{http://www.w3.org/XML/1998/namespace}`` -> ``xml:``
  (preserving ``xml:space="preserve"``), and writes XML through a pure-stdlib
  recursive serializer.
- **Byte-for-byte Zip member preservation**: Untouched archive members
  (``styles.xml``, ``theme1.xml``, ``media/*``, ``.rels``, ``[Content_Types].xml``,
  untouched slides/sheets) are copied raw without re-serialization.
- **`.xlsx` Append-only SST / InlineStr**: Never mutates existing ``<si>``
  entries in ``xl/sharedStrings.xml``; string edits append new ``<si>`` entries
  at the end (updating ``count`` / ``uniqueCount``) or convert the cell to
  ``t="inlineStr"``.
- **`.xlsx` Formula & Recalc protection**: Refuses literal overwrite of cells
  containing ``<f>`` unless ``mode="replace_formula"`` or ``mode="set_formula"``
  is explicitly specified; clears stale ``<v>`` caches on formula cells and
  writes ``<calcPr fullCalcOnLoad="1"/>`` in ``xl/workbook.xml``.
- **`.docx` / `.pptx` Run-level style preservation**: Replaces ``<w:r>/<w:t>``
  or ``<a:r>/<a:t>`` by ``(para_id, run_idx)`` or substring anchor while
  preserving ``<w:pPr>``, ``<w:rPr>``, adjacent bookmarks/drawings/fields, and
  multi-run formatting.
"""

from __future__ import annotations

import importlib.util
import io
import math
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Sequence

_XML_NS = "http://www.w3.org/XML/1998/namespace"
_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_S_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
_W14_NS = "http://schemas.microsoft.com/office/word/2010/wordml"

_KNOWN_PREFIXES = {
    _XML_NS: "xml",
    _W_NS: "w",
    _R_NS: "r",
    _S_NS: "s",
    _A_NS: "a",
    _P_NS: "p",
    _W14_NS: "w14",
    "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing": "wp",
    "http://schemas.openxmlformats.org/drawingml/2006/picture": "pic",
    "http://schemas.openxmlformats.org/markup-compatibility/2006": "mc",
    "http://schemas.openxmlformats.org/package/2006/relationships": "rel",
    "http://schemas.openxmlformats.org/package/2006/content-types": "ct",
}

_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_XML_DECL_RE = re.compile(rb"^\s*(<\?xml\b[^?]*\?>)")


class FormulaProtectionError(ValueError):
    """Raised when attempting to overwrite a formula cell without explicit formula mode."""


class PatchTargetNotFoundError(KeyError):
    """Raised when a patch target (paragraph, run, anchor, sheet, or slide) cannot be located."""


def optional_office_available() -> dict[str, bool]:
    """Report availability of optional ``[office]`` enhancement packages."""
    return {
        "python-docx": importlib.util.find_spec("docx") is not None,
        "openpyxl": importlib.util.find_spec("openpyxl") is not None,
        "python-pptx": importlib.util.find_spec("pptx") is not None,
    }


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def resolve_opc_target(base_dir: str, target: str) -> str:
    """Resolve an ECMA-376 OPC relationship ``Target`` (leading ``/`` is package-root relative)."""
    t = str(target or "").strip().replace("\\", "/")
    if not t:
        return ""
    if t.startswith("/"):
        return posixpath.normpath(t.lstrip("/"))
    return posixpath.normpath(posixpath.join(base_dir, t))


def _split_qname(tag: str) -> tuple[str | None, str]:
    if tag.startswith("{"):
        uri, local = tag[1:].split("}", 1)
        return uri, local
    return None, tag


def _escape_text(val: str) -> str:
    clean = _XML_ILLEGAL_RE.sub("", val)
    return clean.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _escape_attr(val: str) -> str:
    return _escape_text(val).replace('"', "&quot;")


def _parse_xml_with_ns(xml_bytes: bytes) -> tuple[ET.Element, dict[int, list[tuple[str, str]]], str]:
    """Parse XML capturing exact per-element namespace prefix declarations without global state."""
    m_decl = _XML_DECL_RE.match(xml_bytes)
    xml_decl = (
        m_decl.group(1).decode("utf-8", errors="replace")
        if m_decl
        else '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    )

    elem_decls: dict[int, list[tuple[str, str]]] = {}
    pending_ns: list[tuple[str, str]] = []
    root: ET.Element | None = None

    for event, payload in ET.iterparse(io.BytesIO(xml_bytes), events=("start", "start-ns")):
        if event == "start-ns":
            prefix, uri = payload
            pending_ns.append((str(prefix or ""), str(uri)))
        elif event == "start":
            elem = payload
            if root is None:
                root = elem
            if pending_ns:
                elem_decls[id(elem)] = list(pending_ns)
                pending_ns.clear()

    if root is None:
        raise ET.ParseError("Empty XML document")
    return root, elem_decls, xml_decl


def _serialize_xml_lossless(
    root: ET.Element,
    elem_decls: dict[int, list[tuple[str, str]]],
    *,
    xml_decl: str = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
) -> bytes:
    """Thread-safe pure-stdlib XML serializer preserving exact original prefixes and ``xml:space``."""
    synthetic_counter = 0

    def _alloc_prefix(uri: str, scope: dict[str, str], extra_decls: list[tuple[str, str]], *, is_attr: bool) -> str:
        nonlocal synthetic_counter
        if uri in scope:
            pfx = scope[uri]
            if not (is_attr and pfx == ""):
                return pfx
        cand = _KNOWN_PREFIXES.get(uri, "")
        if not cand or (cand in scope.values()):
            while True:
                cand = f"ns{synthetic_counter}"
                synthetic_counter += 1
                if cand not in scope.values():
                    break
        if not is_attr or cand != "":
            scope[uri] = cand
            extra_decls.append((cand, uri))
        return cand

    def _format_tag(qname: str, scope: dict[str, str], extra_decls: list[tuple[str, str]], *, is_attr: bool) -> str:
        uri, local = _split_qname(qname)
        if uri is None:
            return local
        if uri == _XML_NS:
            return f"xml:{local}"
        pfx = scope.get(uri)
        if pfx is None or (is_attr and pfx == ""):
            pfx = _alloc_prefix(uri, scope, extra_decls, is_attr=is_attr)
        return f"{pfx}:{local}" if pfx else local

    out: list[str] = [xml_decl]

    def _walk(elem: ET.Element, parent_scope: dict[str, str]) -> None:
        scope = dict(parent_scope)
        scope[_XML_NS] = "xml"
        decls = list(elem_decls.get(id(elem), []))
        for pfx, uri in decls:
            scope[uri] = pfx

        extra_decls: list[tuple[str, str]] = []
        tag_str = _format_tag(elem.tag, scope, extra_decls, is_attr=False)

        attrs_out: list[tuple[str, str]] = []
        seen_attr_keys: set[str] = set()
        for pfx, uri in decls + extra_decls:
            if uri == _XML_NS:
                continue
            attr_name = "xmlns" if pfx == "" else f"xmlns:{pfx}"
            if attr_name not in seen_attr_keys:
                attrs_out.append((attr_name, uri))
                seen_attr_keys.add(attr_name)

        has_xml_space = False
        for k, v in elem.attrib.items():
            k_str = _format_tag(k, scope, extra_decls, is_attr=True)
            if k_str == "xml:space":
                has_xml_space = True
            if k_str not in seen_attr_keys:
                attrs_out.append((k_str, str(v)))
                seen_attr_keys.add(k_str)

        # Ensure any extra_decls discovered during attribute formatting are emitted on this element
        if extra_decls:
            for pfx, uri in extra_decls:
                if uri == _XML_NS:
                    continue
                attr_name = "xmlns" if pfx == "" else f"xmlns:{pfx}"
                if attr_name not in seen_attr_keys:
                    attrs_out.insert(0, (attr_name, uri))
                    seen_attr_keys.add(attr_name)

        # Preserve leading/trailing whitespace on OOXML <t> leaves
        if (
            not has_xml_space
            and _local_name(elem.tag) == "t"
            and elem.text
            and (elem.text[:1].isspace() or elem.text[-1:].isspace())
        ):
            attrs_out.append(("xml:space", "preserve"))

        attr_txt = "".join(f' {k}="{_escape_attr(v)}"' for k, v in attrs_out)
        children = list(elem)
        if not children and (elem.text is None or elem.text == ""):
            out.append(f"<{tag_str}{attr_txt}/>")
        else:
            out.append(f"<{tag_str}{attr_txt}>")
            if elem.text:
                out.append(_escape_text(elem.text))
            for ch in children:
                _walk(ch, scope)
                if ch.tail:
                    out.append(_escape_text(ch.tail))
            out.append(f"</{tag_str}>")

    _walk(root, {_XML_NS: "xml"})
    return "".join(out).encode("utf-8")


def _write_patched_zip(
    source_bytes: bytes,
    modified_members: dict[str, bytes],
) -> bytes:
    """Copy source Zip archive replacing only ``modified_members``; preserve all others byte-for-byte."""
    out_buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(source_bytes), "r") as zf_in:
        with zipfile.ZipFile(out_buf, "w") as zf_out:
            seen: set[str] = set()
            for info in zf_in.infolist():
                name = info.filename
                seen.add(name)
                if name in modified_members:
                    new_info = zipfile.ZipInfo(filename=name, date_time=info.date_time)
                    new_info.compress_type = info.compress_type if info.compress_type in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED} else zipfile.ZIP_DEFLATED
                    new_info.external_attr = info.external_attr
                    zf_out.writestr(new_info, modified_members[name])
                else:
                    raw = zf_in.read(name)
                    copy_info = zipfile.ZipInfo(filename=name, date_time=info.date_time)
                    copy_info.compress_type = info.compress_type if info.compress_type in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED} else zipfile.ZIP_DEFLATED
                    copy_info.external_attr = info.external_attr
                    zf_out.writestr(copy_info, raw)
            for name, data in modified_members.items():
                if name not in seen:
                    zf_out.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)
    return out_buf.getvalue()


def _col_index(cell_ref: str) -> int:
    letters = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _parse_cell_coord(ref: str) -> tuple[int, int]:
    m = re.match(r"^([A-Za-z]+)(\d+)$", ref.strip())
    if not m:
        return (1, 0)
    return (int(m.group(2)), _col_index(m.group(1)))


def _set_xml_space_preserve(t_el: ET.Element, text: str) -> None:
    space_key = f"{{{_XML_NS}}}space"
    if text and (text[:1].isspace() or text[-1:].isspace()):
        t_el.attrib[space_key] = "preserve"
    elif space_key in t_el.attrib:
        del t_el.attrib[space_key]


# ---------------------------------------------------------------------------
# DOCX & PPTX Run-level style-preserving helpers
# ---------------------------------------------------------------------------

def _collect_docx_text_runs(p_el: ET.Element) -> list[tuple[int, ET.Element, ET.Element]]:
    """Collect ``(run_idx, r_elem, t_elem)`` inside ``p_el``, skipping ``txbxContent``, ``del``, ``Fallback``."""
    runs: list[tuple[int, ET.Element, ET.Element]] = []
    run_counter = 0

    def walk(node: ET.Element) -> None:
        nonlocal run_counter
        for child in node:
            ln = _local_name(child.tag)
            if ln in {"txbxContent", "del", "Fallback", "pPr"}:
                continue
            if ln == "r":
                t_el = next((c for c in child if _local_name(c.tag) == "t"), None)
                if t_el is not None:
                    runs.append((run_counter, child, t_el))
                    run_counter += 1
                else:
                    # Check if this run contains nested non-txbx elements? Still count as run if it has instrText? No, run_idx indexes text runs or all <w:r>?
                    # Wait: index all direct/inline <w:r> elements consistently so run_idx matches inspect_office_file!
                    run_counter += 1
            elif ln in {"hyperlink", "sdt", "sdtContent", "ins", "smartTag", "AlternateContent", "Choice"}:
                walk(child)

    walk(p_el)
    return runs


def _collect_drawing_text_runs(p_el: ET.Element) -> list[tuple[int, ET.Element, ET.Element]]:
    """Collect ``(run_idx, a:r, a:t)`` inside a DrawingML ``<a:p>`` paragraph."""
    runs: list[tuple[int, ET.Element, ET.Element]] = []
    run_counter = 0
    for child in p_el:
        ln = _local_name(child.tag)
        if ln == "r":
            t_el = next((c for c in child if _local_name(c.tag) == "t"), None)
            if t_el is not None:
                runs.append((run_counter, child, t_el))
            run_counter += 1
        elif ln == "fld":
            t_el = next((c for c in child if _local_name(c.tag) == "t"), None)
            if t_el is not None:
                runs.append((run_counter, child, t_el))
            run_counter += 1
    return runs


def _replace_anchor_in_runs(
    runs: list[tuple[int, ET.Element, ET.Element]],
    anchor: str,
    replacement: str,
    *,
    replace_all: bool = False,
) -> int:
    """Replace ``anchor`` substring across ``runs`` while preserving per-run styling."""
    if not anchor:
        raise ValueError("anchor must be non-empty")
    count = 0
    while True:
        spans: list[tuple[int, int, ET.Element]] = []
        buf: list[str] = []
        pos = 0
        for _ridx, _r_el, t_el in runs:
            txt = t_el.text or ""
            spans.append((pos, pos + len(txt), t_el))
            buf.append(txt)
            pos += len(txt)
        full = "".join(buf)
        hit = full.find(anchor)
        if hit == -1:
            break
        hit_end = hit + len(anchor)

        overlapping = [
            (idx, s, e, t_el)
            for idx, (s, e, t_el) in enumerate(spans)
            if e > hit and s < hit_end
        ]
        if not overlapping:
            break

        if len(overlapping) == 1:
            _idx, s, _e, t_el = overlapping[0]
            old_txt = t_el.text or ""
            local_start = hit - s
            local_end = hit_end - s
            new_txt = old_txt[:local_start] + replacement + old_txt[local_end:]
            t_el.text = new_txt
            _set_xml_space_preserve(t_el, new_txt)
        else:
            # First overlapping run keeps prefix + replacement; middle runs become empty; last keeps suffix.
            _i0, s0, _e0, t0 = overlapping[0]
            _il, sl, _el, tl = overlapping[-1]
            prefix = (t0.text or "")[: hit - s0]
            suffix = (tl.text or "")[hit_end - sl :]
            new_first = prefix + replacement
            t0.text = new_first
            _set_xml_space_preserve(t0, new_first)
            for _, _, _, t_mid in overlapping[1:-1]:
                t_mid.text = ""
                _set_xml_space_preserve(t_mid, "")
            tl.text = suffix
            _set_xml_space_preserve(tl, suffix)

        count += 1
        if not replace_all:
            break
    return count


def _get_para_id(p_el: ET.Element) -> str | None:
    for k, v in p_el.attrib.items():
        if _local_name(k) == "paraId":
            return str(v)
    return None


class OOXMLPatchEngine:
    """Thread-safe lossless partial patcher for `.docx`, `.xlsx`, and `.pptx` archives."""

    @staticmethod
    def patch_bytes(
        source_bytes: bytes,
        ext: str,
        operations: Sequence[dict[str, Any]],
    ) -> bytes:
        clean_ext = str(ext or "").strip().lower().lstrip(".")
        if clean_ext == "docx":
            return OOXMLPatchEngine.patch_docx_bytes(source_bytes, operations)
        if clean_ext == "xlsx":
            return OOXMLPatchEngine.patch_xlsx_bytes(source_bytes, operations)
        if clean_ext == "pptx":
            return OOXMLPatchEngine.patch_pptx_bytes(source_bytes, operations)
        raise ValueError(f"Unsupported OOXML extension '.{clean_ext}'")

    @staticmethod
    def patch_file(
        source_path: Path | str,
        operations: Sequence[dict[str, Any]],
        *,
        output_path: Path | str | None = None,
    ) -> bytes:
        src = Path(source_path)
        raw = src.read_bytes()
        patched = OOXMLPatchEngine.patch_bytes(raw, src.suffix, operations)
        if output_path is not None:
            out_p = Path(output_path)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(patched)
        return patched

    # -- DOCX --------------------------------------------------------------- #

    @staticmethod
    def patch_docx_bytes(source_bytes: bytes, operations: Sequence[dict[str, Any]]) -> bytes:
        if not operations:
            return source_bytes
        with zipfile.ZipFile(io.BytesIO(source_bytes), "r") as zf:
            if "word/document.xml" not in zf.namelist():
                raise ValueError("Invalid .docx archive: missing word/document.xml")
            doc_bytes = zf.read("word/document.xml")

        root, elem_decls, xml_decl = _parse_xml_with_ns(doc_bytes)
        paragraphs = [el for el in root.iter() if _local_name(el.tag) == "p"]

        para_by_id: dict[str, ET.Element] = {}
        for idx, p in enumerate(paragraphs):
            pid = _get_para_id(p)
            if pid:
                para_by_id[pid] = p
            para_by_id[f"p{idx}"] = p

        for op in operations:
            if not isinstance(op, dict):
                raise ValueError("Each operation must be a dict")
            para_id = op.get("para_id")
            para_idx = op.get("para_idx")
            run_idx = op.get("run_idx")
            anchor = op.get("anchor")
            replace_all = bool(op.get("replace_all", False))

            target_paras: list[ET.Element]
            if para_id is not None:
                key = str(para_id)
                if key not in para_by_id:
                    raise PatchTargetNotFoundError(f"DOCX paragraph para_id='{key}' not found")
                target_paras = [para_by_id[key]]
            elif para_idx is not None:
                p_i = int(para_idx)
                if p_i < 0 or p_i >= len(paragraphs):
                    raise PatchTargetNotFoundError(f"DOCX paragraph para_idx={p_i} out of range")
                target_paras = [paragraphs[p_i]]
            else:
                target_paras = paragraphs

            if run_idx is not None and anchor is None:
                if len(target_paras) != 1:
                    raise ValueError("run_idx targeting requires para_id or para_idx")
                p_el = target_paras[0]
                runs = _collect_docx_text_runs(p_el)
                r_i = int(run_idx)
                match_run = next((t_el for idx_r, _r, t_el in runs if idx_r == r_i), None)
                if match_run is None:
                    raise PatchTargetNotFoundError(f"DOCX run_idx={r_i} not found in paragraph")
                new_text = str(op.get("text") if "text" in op else op.get("replace", ""))
                match_run.text = new_text
                _set_xml_space_preserve(match_run, new_text)
            elif anchor is not None:
                replacement = str(op.get("replace") if "replace" in op else op.get("text", ""))
                hits = 0
                for p_el in target_paras:
                    runs = _collect_docx_text_runs(p_el)
                    if not runs:
                        continue
                    if run_idx is not None:
                        runs = [r for r in runs if r[0] == int(run_idx)]
                    hits += _replace_anchor_in_runs(
                        runs,
                        str(anchor),
                        replacement,
                        replace_all=replace_all,
                    )
                    if hits > 0 and not replace_all:
                        break
                if hits == 0:
                    raise PatchTargetNotFoundError(f"DOCX anchor '{anchor}' not found")
            else:
                raise ValueError("DOCX patch operation requires either (para_id/para_idx + run_idx) or anchor")

        patched_doc = _serialize_xml_lossless(root, elem_decls, xml_decl=xml_decl)
        return _write_patched_zip(source_bytes, {"word/document.xml": patched_doc})

    # -- PPTX --------------------------------------------------------------- #

    @staticmethod
    def patch_pptx_bytes(source_bytes: bytes, operations: Sequence[dict[str, Any]]) -> bytes:
        if not operations:
            return source_bytes
        with zipfile.ZipFile(io.BytesIO(source_bytes), "r") as zf:
            names = set(zf.namelist())
            slide_files = sorted(
                (n for n in names if re.match(r"^ppt/slides/slide\d+\.xml$", n)),
                key=lambda s: int(re.search(r"(\d+)", s).group(1)),  # type: ignore[union-attr]
            )
            if "ppt/presentation.xml" in names and "ppt/_rels/presentation.xml.rels" in names:
                rels_root, _, _ = _parse_xml_with_ns(zf.read("ppt/_rels/presentation.xml.rels"))
                rid_map = {
                    r.attrib.get("Id", ""): resolve_opc_target("ppt", r.attrib.get("Target", ""))
                    for r in rels_root.iter()
                    if _local_name(r.tag) == "Relationship"
                }
                pres_root, _, _ = _parse_xml_with_ns(zf.read("ppt/presentation.xml"))
                ordered = []
                for sid in pres_root.iter():
                    if _local_name(sid.tag) != "sldId":
                        continue
                    rid = next((v for k, v in sid.attrib.items() if _local_name(k) == "id"), "")
                    tgt = rid_map.get(rid, "")
                    if tgt in names:
                        ordered.append(tgt)
                if ordered:
                    slide_files = ordered

            slide_raw_cache: dict[str, bytes] = {sf: zf.read(sf) for sf in slide_files}

        parsed_slides: dict[str, tuple[ET.Element, dict[int, list[tuple[str, str]]], str]] = {}
        dirty_slides: set[str] = set()

        def _get_slide_tree(sfile: str) -> tuple[ET.Element, dict[int, list[tuple[str, str]]], str]:
            if sfile not in parsed_slides:
                parsed_slides[sfile] = _parse_xml_with_ns(slide_raw_cache[sfile])
            return parsed_slides[sfile]

        for op in operations:
            if not isinstance(op, dict):
                raise ValueError("Each operation must be a dict")
            slide_idx = op.get("slide_idx")
            slide_num = op.get("slide_number")
            if slide_idx is not None:
                s_i = int(slide_idx)
                if s_i < 0 or s_i >= len(slide_files):
                    raise PatchTargetNotFoundError(f"PPTX slide_idx={s_i} out of range")
                cand_slides = [slide_files[s_i]]
            elif slide_num is not None:
                s_i = int(slide_num) - 1
                if s_i < 0 or s_i >= len(slide_files):
                    raise PatchTargetNotFoundError(f"PPTX slide_number={slide_num} out of range")
                cand_slides = [slide_files[s_i]]
            else:
                cand_slides = list(slide_files)

            para_id = op.get("para_id")
            para_idx = op.get("para_idx")
            run_idx = op.get("run_idx")
            anchor = op.get("anchor")
            replace_all = bool(op.get("replace_all", False))

            matched_any = False
            for sfile in cand_slides:
                sroot, _decls, _decl = _get_slide_tree(sfile)
                paras = [el for el in sroot.iter() if _local_name(el.tag) == "p"]

                if para_id is not None:
                    key = str(para_id)
                    p_map = {f"p{i}": p for i, p in enumerate(paras)}
                    if key not in p_map:
                        continue
                    target_paras = [p_map[key]]
                elif para_idx is not None:
                    p_i = int(para_idx)
                    if p_i < 0 or p_i >= len(paras):
                        continue
                    target_paras = [paras[p_i]]
                else:
                    target_paras = paras

                if run_idx is not None and anchor is None:
                    if len(target_paras) != 1:
                        raise ValueError("run_idx targeting requires para_id or para_idx")
                    runs = _collect_drawing_text_runs(target_paras[0])
                    r_i = int(run_idx)
                    t_el = next((t for ir, _r, t in runs if ir == r_i), None)
                    if t_el is None:
                        continue
                    new_text = str(op.get("text") if "text" in op else op.get("replace", ""))
                    t_el.text = new_text
                    _set_xml_space_preserve(t_el, new_text)
                    dirty_slides.add(sfile)
                    matched_any = True
                    break
                elif anchor is not None:
                    replacement = str(op.get("replace") if "replace" in op else op.get("text", ""))
                    hits = 0
                    for p_el in target_paras:
                        runs = _collect_drawing_text_runs(p_el)
                        if not runs:
                            continue
                        if run_idx is not None:
                            runs = [r for r in runs if r[0] == int(run_idx)]
                        hits += _replace_anchor_in_runs(
                            runs,
                            str(anchor),
                            replacement,
                            replace_all=replace_all,
                        )
                        if hits > 0:
                            dirty_slides.add(sfile)
                            matched_any = True
                            if not replace_all:
                                break
                    if matched_any and not replace_all:
                        break
                else:
                    raise ValueError("PPTX patch operation requires either (para_id/para_idx + run_idx) or anchor")

            if not matched_any:
                raise PatchTargetNotFoundError(f"PPTX patch target not found: {op}")

        modified: dict[str, bytes] = {}
        for sfile in dirty_slides:
            sroot, decls, decl = parsed_slides[sfile]
            modified[sfile] = _serialize_xml_lossless(sroot, decls, xml_decl=decl)
        return _write_patched_zip(source_bytes, modified)

    # -- XLSX --------------------------------------------------------------- #

    @staticmethod
    def patch_xlsx_bytes(source_bytes: bytes, operations: Sequence[dict[str, Any]]) -> bytes:
        if not operations:
            return source_bytes

        with zipfile.ZipFile(io.BytesIO(source_bytes), "r") as zf:
            names = set(zf.namelist())
            if "xl/workbook.xml" not in names:
                raise ValueError("Invalid .xlsx archive: missing xl/workbook.xml")
            wb_bytes = zf.read("xl/workbook.xml")
            wb_rels_bytes = zf.read("xl/_rels/workbook.xml.rels") if "xl/_rels/workbook.xml.rels" in names else b""
            sst_bytes = zf.read("xl/sharedStrings.xml") if "xl/sharedStrings.xml" in names else None

            wb_root, wb_decls, wb_decl = _parse_xml_with_ns(wb_bytes)
            rid_map: dict[str, str] = {}
            if wb_rels_bytes:
                rels_root, _, _ = _parse_xml_with_ns(wb_rels_bytes)
                for r in rels_root.iter():
                    if _local_name(r.tag) == "Relationship":
                        rid_map[r.attrib.get("Id", "")] = resolve_opc_target("xl", r.attrib.get("Target", ""))

            sheets: list[tuple[str, str]] = []
            for sh in wb_root.iter():
                if _local_name(sh.tag) == "sheet":
                    sname = sh.attrib.get("name", "Sheet")
                    rid = next((v for k, v in sh.attrib.items() if _local_name(k) == "id"), "")
                    tgt = rid_map.get(rid, "")
                    if tgt in names:
                        sheets.append((sname, tgt))
            if not sheets:
                for n in sorted(names):
                    if re.match(r"^xl/worksheets/sheet\d+\.xml$", n):
                        sheets.append((Path(n).stem, n))

            sheet_raw: dict[str, bytes] = {tgt: zf.read(tgt) for _, tgt in sheets}

        sheet_by_name = {name: tgt for name, tgt in sheets}
        parsed_sheets: dict[str, tuple[ET.Element, dict[int, list[tuple[str, str]]], str]] = {}
        dirty_sheets: set[str] = set()

        sst_parsed: tuple[ET.Element, dict[int, list[tuple[str, str]]], str] | None = None
        sst_dirty = False
        sst_count = 0

        def _get_sst() -> tuple[ET.Element, dict[int, list[tuple[str, str]]], str]:
            nonlocal sst_parsed, sst_count
            if sst_parsed is None:
                assert sst_bytes is not None
                sst_parsed = _parse_xml_with_ns(sst_bytes)
                sst_count = sum(1 for c in sst_parsed[0] if _local_name(c.tag) == "si")
            return sst_parsed

        def _append_sst_string(text: str) -> int:
            nonlocal sst_dirty, sst_count
            sst_root, _decls, _decl = _get_sst()
            uri, _ = _split_qname(sst_root.tag)
            ns_prefix = f"{{{uri}}}" if uri else ""
            si_el = ET.Element(f"{ns_prefix}si")
            t_el = ET.SubElement(si_el, f"{ns_prefix}t")
            clean_txt = _XML_ILLEGAL_RE.sub("", text)
            t_el.text = clean_txt
            _set_xml_space_preserve(t_el, clean_txt)
            sst_root.append(si_el)
            new_idx = sst_count
            sst_count += 1
            if "uniqueCount" in sst_root.attrib:
                sst_root.attrib["uniqueCount"] = str(sst_count)
            if "count" in sst_root.attrib:
                try:
                    prev_c = int(sst_root.attrib["count"])
                    sst_root.attrib["count"] = str(prev_c + 1)
                except ValueError:
                    sst_root.attrib["count"] = str(sst_count)
            sst_dirty = True
            return new_idx

        def _get_sheet_tree(tgt: str) -> tuple[ET.Element, dict[int, list[tuple[str, str]]], str]:
            if tgt not in parsed_sheets:
                parsed_sheets[tgt] = _parse_xml_with_ns(sheet_raw[tgt])
            return parsed_sheets[tgt]

        def _find_or_create_cell(sroot: ET.Element, cell_ref: str) -> ET.Element:
            target_ref = cell_ref.strip().upper()
            target_row, target_col = _parse_cell_coord(target_ref)
            uri, _ = _split_qname(sroot.tag)
            ns_p = f"{{{uri}}}" if uri else ""

            sheet_data = next((c for c in sroot if _local_name(c.tag) == "sheetData"), None)
            if sheet_data is None:
                sheet_data = ET.SubElement(sroot, f"{ns_p}sheetData")

            row_el: ET.Element | None = None
            insert_row_idx = len(sheet_data)
            for idx, r_el in enumerate(sheet_data):
                if _local_name(r_el.tag) != "row":
                    continue
                r_attr = r_el.attrib.get("r", "")
                if r_attr.isdigit():
                    rn = int(r_attr)
                    if rn == target_row:
                        row_el = r_el
                        break
                    if rn > target_row:
                        insert_row_idx = idx
                        break

            if row_el is None:
                row_el = ET.Element(f"{ns_p}row", {"r": str(target_row)})
                sheet_data.insert(insert_row_idx, row_el)

            insert_cell_idx = len(row_el)
            for idx, c_el in enumerate(row_el):
                if _local_name(c_el.tag) != "c":
                    continue
                cref = c_el.attrib.get("r", "").upper()
                if cref == target_ref:
                    return c_el
                if cref and _col_index(cref) > target_col:
                    insert_cell_idx = idx
                    break

            new_c = ET.Element(f"{ns_p}c", {"r": target_ref})
            row_el.insert(insert_cell_idx, new_c)
            return new_c

        for op in operations:
            if not isinstance(op, dict):
                raise ValueError("Each operation must be a dict")
            if "sheet" in op and op["sheet"] is not None:
                sh_name = str(op["sheet"])
                if sh_name not in sheet_by_name:
                    raise PatchTargetNotFoundError(f"XLSX sheet '{sh_name}' not found")
                tgt_path = sheet_by_name[sh_name]
                disp_sheet = sh_name
            elif "sheet_index" in op and op["sheet_index"] is not None:
                s_i = int(op["sheet_index"])
                if s_i < 0 or s_i >= len(sheets):
                    raise PatchTargetNotFoundError(f"XLSX sheet_index={s_i} out of range")
                disp_sheet, tgt_path = sheets[s_i]
            else:
                disp_sheet, tgt_path = sheets[0]

            cell_ref = str(op.get("cell") or "").strip().upper()
            if not re.match(r"^[A-Z]+\d+$", cell_ref):
                raise ValueError(f"Invalid XLSX cell coordinate '{cell_ref}'")

            mode = str(op.get("mode") or "safe").strip().lower()
            string_mode = str(op.get("string_mode") or ("inline_str" if op.get("inline_str") else "append_sst")).strip().lower()
            has_formula_arg = "formula" in op and op["formula"] is not None

            sroot, _decls, _decl = _get_sheet_tree(tgt_path)
            c_el = _find_or_create_cell(sroot, cell_ref)
            uri, _ = _split_qname(sroot.tag)
            ns_p = f"{{{uri}}}" if uri else ""

            existing_f = next((ch for ch in c_el if _local_name(ch.tag) == "f"), None)
            if existing_f is not None and mode not in {"replace_formula", "set_formula"}:
                raise FormulaProtectionError(
                    f"Cell '{disp_sheet}!{cell_ref}' contains a formula (<f>); refusing overwrite under mode='{mode}'. "
                    "Use mode='replace_formula' or mode='set_formula'."
                )

            def _clear_cell_payload(keep_f: bool = False) -> None:
                for ch in list(c_el):
                    ln = _local_name(ch.tag)
                    if keep_f and ln == "f":
                        continue
                    if ln in {"f", "v", "is"}:
                        c_el.remove(ch)

            if mode == "set_formula" or (has_formula_arg and mode != "replace_formula"):
                raw_formula = str(op.get("formula") if has_formula_arg else op.get("value") or "").strip()
                if raw_formula.startswith("="):
                    raw_formula = raw_formula[1:].strip()
                if not raw_formula:
                    raise ValueError("Formula cannot be empty when mode='set_formula'")
                _clear_cell_payload(keep_f=True)
                if existing_f is None:
                    existing_f = ET.Element(f"{ns_p}f")
                    c_el.insert(0, existing_f)
                existing_f.text = _XML_ILLEGAL_RE.sub("", raw_formula)
                c_el.attrib.pop("t", None)
                dirty_sheets.add(tgt_path)
            else:
                val = op.get("value")
                if isinstance(val, str) and val.startswith("=") and len(val) > 1 and mode == "replace_formula":
                    _clear_cell_payload(keep_f=False)
                    f_el = ET.SubElement(c_el, f"{ns_p}f")
                    f_el.text = _XML_ILLEGAL_RE.sub("", val[1:].strip())
                    c_el.attrib.pop("t", None)
                elif val is None:
                    _clear_cell_payload(keep_f=False)
                    c_el.attrib.pop("t", None)
                elif isinstance(val, bool):
                    _clear_cell_payload(keep_f=False)
                    c_el.attrib["t"] = "b"
                    v_el = ET.SubElement(c_el, f"{ns_p}v")
                    v_el.text = "1" if val else "0"
                elif isinstance(val, (int, float)) and math.isfinite(float(val)):
                    _clear_cell_payload(keep_f=False)
                    c_el.attrib.pop("t", None)
                    v_el = ET.SubElement(c_el, f"{ns_p}v")
                    v_el.text = str(val)
                else:
                    s_val = str(val)
                    _clear_cell_payload(keep_f=False)
                    if string_mode == "inline_str" or sst_bytes is None:
                        c_el.attrib["t"] = "inlineStr"
                        is_el = ET.SubElement(c_el, f"{ns_p}is")
                        t_el = ET.SubElement(is_el, f"{ns_p}t")
                        clean_s = _XML_ILLEGAL_RE.sub("", s_val)
                        t_el.text = clean_s
                        _set_xml_space_preserve(t_el, clean_s)
                    else:
                        new_sst_idx = _append_sst_string(s_val)
                        c_el.attrib["t"] = "s"
                        v_el = ET.SubElement(c_el, f"{ns_p}v")
                        v_el.text = str(new_sst_idx)
                dirty_sheets.add(tgt_path)

        # Clear stale cached <v> on all formula cells across the workbook
        for _sname, tgt_path in sheets:
            sh_root, sh_decls, sh_decl = _get_sheet_tree(tgt_path)
            cleared_any = False
            for c_el in sh_root.iter():
                if _local_name(c_el.tag) != "c":
                    continue
                has_f = any(_local_name(ch.tag) == "f" for ch in c_el)
                if not has_f:
                    continue
                for ch in list(c_el):
                    if _local_name(ch.tag) == "v":
                        c_el.remove(ch)
                        cleared_any = True
            if cleared_any:
                dirty_sheets.add(tgt_path)

        # Ensure <calcPr fullCalcOnLoad="1"/> in xl/workbook.xml
        wb_uri, _ = _split_qname(wb_root.tag)
        wb_ns_p = f"{{{wb_uri}}}" if wb_uri else ""
        calc_pr = next((c for c in wb_root if _local_name(c.tag) == "calcPr"), None)
        if calc_pr is None:
            calc_pr = ET.SubElement(wb_root, f"{wb_ns_p}calcPr")
        calc_pr.attrib["fullCalcOnLoad"] = "1"

        modified: dict[str, bytes] = {
            "xl/workbook.xml": _serialize_xml_lossless(wb_root, wb_decls, xml_decl=wb_decl),
        }
        if sst_dirty and sst_parsed is not None:
            modified["xl/sharedStrings.xml"] = _serialize_xml_lossless(
                sst_parsed[0], sst_parsed[1], xml_decl=sst_parsed[2]
            )
        for tgt_path in dirty_sheets:
            sh_root, sh_decls, sh_decl = parsed_sheets[tgt_path]
            modified[tgt_path] = _serialize_xml_lossless(sh_root, sh_decls, xml_decl=sh_decl)

        return _write_patched_zip(source_bytes, modified)
