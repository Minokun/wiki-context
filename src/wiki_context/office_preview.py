"""Structured Office JSON inspector and isolated visual preview renderer.

Provides:
- ``inspect_office_file()``: pure-stdlib structured JSON extractor for
  ``.docx`` (outline / paragraphs / runs / tables), ``.xlsx`` (sheets / headers /
  first 50 rows / merges / formula markers), and ``.pptx`` (slides / textboxes /
  runs / tables / speaker notes).
- ``render_office_preview()``: isolated LibreOffice (``soffice``) -> PDF ->
  ``pdftoppm`` PNG renderer with ``-env:UserInstallation=file://{tmp_profile}``,
  30s process-group timeout kill, ``(aid, rev)`` disk caching, and clean
  non-blocking degradation when ``soffice`` or ``pdftoppm`` is unavailable.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import posixpath
import re
import shutil
import signal
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from .extract import MAX_ARCHIVE_MEMBER_BYTES, _collect_zip_media
from .state_lock import atomic_write_json, resolve_external_tool

DEFAULT_PREVIEW_TIMEOUT_SEC = 30.0
DEFAULT_PREVIEW_MAX_PAGES = 20
DEFAULT_PREVIEW_DPI = 150
DEFAULT_XLSX_PREVIEW_ROWS = 50


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _clean_text(val: str) -> str:
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", val or "").replace("\r\n", "\n").replace("\r", "\n")


def _read_zip_member(zf: zipfile.ZipFile, name: str) -> bytes:
    info = zf.getinfo(name)
    if info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
        raise ValueError(f"Archive member {name} exceeds {MAX_ARCHIVE_MEMBER_BYTES} bytes")
    return zf.read(name)


def _find_all_local(elem: ET.Element, local: str):
    for node in elem.iter():
        if _local_name(node.tag) == local:
            yield node


def _attr_local(elem: ET.Element, local: str, default: str = "") -> str:
    for k, v in elem.attrib.items():
        if _local_name(k) == local:
            return str(v)
    return default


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


# ---------------------------------------------------------------------------
# Structured JSON Inspection
# ---------------------------------------------------------------------------

def _inspect_docx(zf: zipfile.ZipFile, path: Path) -> dict[str, Any]:
    names = set(zf.namelist())
    if "word/document.xml" not in names:
        raise ValueError("Invalid .docx archive: missing word/document.xml")

    style_levels: dict[str, int] = {}
    if "word/styles.xml" in names:
        sroot = ET.fromstring(_read_zip_member(zf, "word/styles.xml"))
        for st in _find_all_local(sroot, "style"):
            sid = _attr_local(st, "styleId")
            name_el = next(_find_all_local(st, "name"), None)
            sname = _attr_local(name_el, "val") if name_el is not None else ""
            m = re.match(r"heading\s*([1-6])", sname, re.I) or re.match(r"标题\s*([1-6])", sname)
            if sid and m:
                style_levels[sid] = int(m.group(1))

    root = ET.fromstring(_read_zip_member(zf, "word/document.xml"))

    outline: list[dict[str, Any]] = []
    paragraphs: list[dict[str, Any]] = []

    for p_idx, p_el in enumerate(el for el in root.iter() if _local_name(el.tag) == "p"):
        para_id = _attr_local(p_el, "paraId") or f"p{p_idx}"
        style_id = ""
        level = 0
        ppr = next((c for c in p_el if _local_name(c.tag) == "pPr"), None)
        if ppr is not None:
            pstyle = next((c for c in ppr if _local_name(c.tag) == "pStyle"), None)
            if pstyle is not None:
                style_id = _attr_local(pstyle, "val")
                level = style_levels.get(style_id, 0)
                if not level and re.match(r"^[1-6]$", style_id):
                    level = int(style_id)

        runs_info: list[dict[str, Any]] = []
        run_counter = 0

        def walk_runs(node: ET.Element) -> None:
            nonlocal run_counter
            for ch in node:
                ln = _local_name(ch.tag)
                if ln in {"txbxContent", "del", "Fallback", "pPr"}:
                    continue
                if ln == "r":
                    t_el = next((c for c in ch if _local_name(c.tag) == "t"), None)
                    rpr = next((c for c in ch if _local_name(c.tag) == "rPr"), None)
                    bold = False
                    italic = False
                    color: str | None = None
                    if rpr is not None:
                        bold = any(_local_name(x.tag) == "b" and _attr_local(x, "val", "1") != "0" for x in rpr)
                        italic = any(_local_name(x.tag) == "i" and _attr_local(x, "val", "1") != "0" for x in rpr)
                        col_el = next((x for x in rpr if _local_name(x.tag) == "color"), None)
                        if col_el is not None:
                            color = _attr_local(col_el, "val") or None
                    if t_el is not None:
                        runs_info.append({
                            "run_idx": run_counter,
                            "text": _clean_text(t_el.text or ""),
                            "bold": bold,
                            "italic": italic,
                            "color": color,
                        })
                    run_counter += 1
                elif ln in {"hyperlink", "sdt", "sdtContent", "ins", "smartTag", "AlternateContent", "Choice"}:
                    walk_runs(ch)

        walk_runs(p_el)
        full_text = "".join(r["text"] for r in runs_info).strip()
        is_heading = 1 <= level <= 6
        para_obj = {
            "para_idx": p_idx,
            "para_id": para_id,
            "style": style_id,
            "is_heading": is_heading,
            "level": level,
            "text": full_text,
            "runs": runs_info,
        }
        paragraphs.append(para_obj)
        if is_heading and full_text:
            outline.append({
                "level": level,
                "text": full_text,
                "para_idx": p_idx,
                "para_id": para_id,
                "style": style_id,
            })

    tables: list[dict[str, Any]] = []
    for t_idx, tbl in enumerate(_find_all_local(root, "tbl")):
        rows: list[list[str]] = []
        for tr in (c for c in tbl if _local_name(c.tag) == "tr"):
            row_cells: list[str] = []
            for tc in (c for c in tr if _local_name(c.tag) == "tc"):
                cell_parts: list[str] = []
                for p in (c for c in tc.iter() if _local_name(c.tag) == "p"):
                    txt = "".join(t.text or "" for t in _find_all_local(p, "t")).strip()
                    if txt:
                        cell_parts.append(_clean_text(txt))
                row_cells.append(" ".join(cell_parts))
            if row_cells:
                rows.append(row_cells)
        tables.append({"table_idx": t_idx, "rows": rows})

    media = _collect_zip_media(zf, "word/media/", min_bytes=1)
    return {
        "format": "docx",
        "file_name": path.name,
        "outline": outline,
        "paragraphs": paragraphs,
        "paragraph_count": len(paragraphs),
        "tables": tables,
        "table_count": len(tables),
        "media": media,
    }


def _inspect_xlsx(zf: zipfile.ZipFile, path: Path, *, max_rows: int = DEFAULT_XLSX_PREVIEW_ROWS) -> dict[str, Any]:
    names = set(zf.namelist())
    shared: list[str] = []
    if "xl/sharedStrings.xml" in names:
        ss_root = ET.fromstring(_read_zip_member(zf, "xl/sharedStrings.xml"))
        for si in (c for c in ss_root if _local_name(c.tag) == "si"):
            shared.append(_clean_text("".join(t.text for t in _find_all_local(si, "t") if t.text)))

    date_style_indices: set[int] = set()
    if "xl/styles.xml" in names:
        st_root = ET.fromstring(_read_zip_member(zf, "xl/styles.xml"))
        custom_fmts: dict[int, str] = {}
        for nf in _find_all_local(st_root, "numFmt"):
            try:
                custom_fmts[int(nf.attrib.get("numFmtId", "-1"))] = nf.attrib.get("formatCode", "")
            except ValueError:
                pass
        cell_xfs = next(_find_all_local(st_root, "cellXfs"), None)
        if cell_xfs is not None:
            for s_idx, xf in enumerate(c for c in cell_xfs if _local_name(c.tag) == "xf"):
                try:
                    fmt_id = int(xf.attrib.get("numFmtId", "0"))
                except ValueError:
                    fmt_id = 0
                code = custom_fmts.get(fmt_id, "").lower()
                if fmt_id in set(range(14, 23)) | {45, 46, 47} or (
                    any(tok in code for tok in ("yy", "mm", "dd")) and "#" not in code
                ):
                    date_style_indices.add(s_idx)

    sheets: list[tuple[str, str]] = []
    if "xl/workbook.xml" in names and "xl/_rels/workbook.xml.rels" in names:
        rels_root = ET.fromstring(_read_zip_member(zf, "xl/_rels/workbook.xml.rels"))
        rid_map = {
            r.attrib.get("Id", ""): posixpath.normpath(posixpath.join("xl", r.attrib.get("Target", "").lstrip("/")))
            for r in _find_all_local(rels_root, "Relationship")
        }
        wb_root = ET.fromstring(_read_zip_member(zf, "xl/workbook.xml"))
        for sh in _find_all_local(wb_root, "sheet"):
            if sh.attrib.get("state") in {"hidden", "veryHidden"}:
                continue
            sname = sh.attrib.get("name", "Sheet")
            rid = _attr_local(sh, "id")
            tgt = rid_map.get(rid, "")
            if tgt in names:
                sheets.append((sname, tgt))
    if not sheets:
        for n in sorted(names):
            if re.match(r"^xl/worksheets/sheet\d+\.xml$", n):
                sheets.append((Path(n).stem, n))

    sheet_summaries: list[dict[str, Any]] = []
    for s_idx, (sname, smember) in enumerate(sheets):
        sroot = ET.fromstring(_read_zip_member(zf, smember))
        cell_matrix: dict[int, dict[int, Any]] = {}
        formulas: list[dict[str, Any]] = []
        formula_cells: dict[str, str] = {}
        max_col = 0

        for r_seq, row_el in enumerate(_find_all_local(sroot, "row"), 1):
            r_attr = row_el.attrib.get("r", "")
            r_num = int(r_attr) if r_attr.isdigit() else r_seq
            row_map = cell_matrix.setdefault(r_num, {})
            for cell in (c for c in row_el if _local_name(c.tag) == "c"):
                cref = cell.attrib.get("r", "A1").upper()
                ctype = cell.attrib.get("t", "")
                s_idx_raw = cell.attrib.get("s", "")
                f_el = next((c for c in cell if _local_name(c.tag) == "f"), None)
                v_el = next((c for c in cell if _local_name(c.tag) == "v"), None)
                is_el = next((c for c in cell if _local_name(c.tag) == "is"), None)

                val: Any = ""
                if ctype == "s" and v_el is not None and v_el.text:
                    try:
                        val = shared[int(v_el.text)]
                    except (ValueError, IndexError):
                        val = v_el.text
                elif ctype == "inlineStr" and is_el is not None:
                    val = _clean_text("".join(t.text for t in _find_all_local(is_el, "t") if t.text))
                elif ctype == "b" and v_el is not None and v_el.text is not None:
                    val = v_el.text.strip() == "1"
                elif v_el is not None and v_el.text is not None:
                    raw_v = v_el.text.strip()
                    if ctype in {"", "n"} and s_idx_raw.isdigit() and int(s_idx_raw) in date_style_indices:
                        try:
                            serial = float(raw_v)
                            val = (dt.datetime(1899, 12, 30) + dt.timedelta(days=serial)).strftime("%Y-%m-%d")
                        except (ValueError, OverflowError):
                            val = raw_v
                    else:
                        try:
                            val = int(raw_v) if raw_v.isdigit() or (raw_v.startswith("-") and raw_v[1:].isdigit()) else float(raw_v)
                        except ValueError:
                            val = raw_v

                c_idx = min(_col_index(cref), 127)
                if f_el is not None:
                    f_txt = f"={_clean_text(f_el.text or '').strip()}"
                    cached = None if val == "" else val
                    formulas.append({
                        "cell": cref,
                        "row": r_num,
                        "col": c_idx,
                        "formula": f_txt,
                        "cached_value": cached,
                    })
                    formula_cells[cref] = f_txt
                    if val == "":
                        val = f_txt

                if val != "":
                    row_map[c_idx] = val
                    max_col = max(max_col, c_idx)

        merges = [
            mc.attrib.get("ref", "")
            for mc in _find_all_local(sroot, "mergeCell")
            if mc.attrib.get("ref", "")
        ]

        sorted_row_nums = sorted(rr for rr, rmap in cell_matrix.items() if rmap)
        width = (max_col + 1) if sorted_row_nums else 0
        all_rows: list[list[Any]] = []
        for rr in sorted_row_nums:
            rmap = cell_matrix[rr]
            all_rows.append([rmap.get(c_i, "") for c_i in range(width)])

        headers = [str(x) for x in all_rows[0]] if all_rows else []
        data_rows = all_rows[1:] if len(all_rows) > 1 else []
        preview_rows = data_rows[:max_rows]
        sheet_summaries.append({
            "name": sname,
            "sheet_index": s_idx,
            "headers": headers,
            "rows": preview_rows,
            "row_count": len(data_rows),
            "total_row_count": len(all_rows),
            "truncated": len(data_rows) > max_rows,
            "merges": merges,
            "formulas": formulas,
            "formula_cells": formula_cells,
            "has_formulas": bool(formulas),
        })

    return {
        "format": "xlsx",
        "file_name": path.name,
        "sheet_count": len(sheet_summaries),
        "sheets": sheet_summaries,
    }


def _inspect_pptx(zf: zipfile.ZipFile, path: Path) -> dict[str, Any]:
    names = set(zf.namelist())
    slide_files = sorted(
        (n for n in names if re.match(r"^ppt/slides/slide\d+\.xml$", n)),
        key=lambda s: int(re.search(r"(\d+)", s).group(1)),  # type: ignore[union-attr]
    )
    if "ppt/presentation.xml" in names and "ppt/_rels/presentation.xml.rels" in names:
        rels_root = ET.fromstring(_read_zip_member(zf, "ppt/_rels/presentation.xml.rels"))
        rid_map = {
            r.attrib.get("Id", ""): posixpath.normpath(posixpath.join("ppt", r.attrib.get("Target", "").lstrip("/")))
            for r in _find_all_local(rels_root, "Relationship")
        }
        pres_root = ET.fromstring(_read_zip_member(zf, "ppt/presentation.xml"))
        ordered = []
        for sid in _find_all_local(pres_root, "sldId"):
            rid = _attr_local(sid, "id")
            tgt = rid_map.get(rid, "")
            if tgt in names:
                ordered.append(tgt)
        if ordered:
            slide_files = ordered

    slides_out: list[dict[str, Any]] = []
    for idx, sfile in enumerate(slide_files):
        sroot = ET.fromstring(_read_zip_member(zf, sfile))
        all_slide_paras = [el for el in sroot.iter() if _local_name(el.tag) == "p"]
        para_idx_map = {id(p): i for i, p in enumerate(all_slide_paras)}

        title_text = ""
        text_boxes: list[dict[str, Any]] = []
        tables: list[list[list[str]]] = []
        shape_idx = 0

        def walk_shapes(container: ET.Element) -> None:
            nonlocal title_text, shape_idx
            for sp in container:
                ln = _local_name(sp.tag)
                if ln in {"cSld", "spTree", "grpSp"}:
                    walk_shapes(sp)
                elif ln == "graphicFrame":
                    for tbl in _find_all_local(sp, "tbl"):
                        rows: list[list[str]] = []
                        for tr in (c for c in tbl if _local_name(c.tag) == "tr"):
                            cells = [
                                _clean_text("".join(t.text for t in _find_all_local(tc, "t") if t.text)).strip()
                                for tc in (c for c in tr if _local_name(c.tag) == "tc")
                            ]
                            if any(cells):
                                rows.append(cells)
                        if rows:
                            tables.append(rows)
                elif ln in {"sp", "cxnSp"}:
                    is_title = any(
                        _local_name(ph.tag) == "ph" and ph.attrib.get("type", "") in {"title", "ctrTitle"}
                        for ph in sp.iter()
                    )
                    paras_info: list[dict[str, Any]] = []
                    for p_el in _find_all_local(sp, "p"):
                        runs_info: list[dict[str, Any]] = []
                        r_counter = 0
                        for ch in p_el:
                            cln = _local_name(ch.tag)
                            if cln in {"r", "fld"}:
                                t_el = next((c for c in ch if _local_name(c.tag) == "t"), None)
                                rpr = next((c for c in ch if _local_name(c.tag) == "rPr"), None)
                                bold = bool(rpr is not None and rpr.attrib.get("b") == "1")
                                italic = bool(rpr is not None and rpr.attrib.get("i") == "1")
                                if t_el is not None:
                                    runs_info.append({
                                        "run_idx": r_counter,
                                        "text": _clean_text(t_el.text or ""),
                                        "bold": bold,
                                        "italic": italic,
                                    })
                                r_counter += 1
                        p_txt = "".join(r["text"] for r in runs_info).strip()
                        p_global_idx = para_idx_map.get(id(p_el), len(paras_info))
                        if p_txt or runs_info:
                            paras_info.append({
                                "para_idx": p_global_idx,
                                "para_id": f"p{p_global_idx}",
                                "text": p_txt,
                                "runs": runs_info,
                            })
                    if paras_info:
                        if is_title and not title_text:
                            title_text = paras_info[0]["text"]
                        text_boxes.append({
                            "shape_idx": shape_idx,
                            "is_title": is_title,
                            "paragraphs": paras_info,
                        })
                        shape_idx += 1

        walk_shapes(sroot)

        notes_text = ""
        s_num_m = re.search(r"slide(\d+)\.xml$", sfile)
        s_num = s_num_m.group(1) if s_num_m else str(idx + 1)
        rels_file = f"ppt/slides/_rels/{Path(sfile).name}.rels"
        note_targets: list[str] = []
        if rels_file in names:
            sr_root = ET.fromstring(_read_zip_member(zf, rels_file))
            for rel_el in _find_all_local(sr_root, "Relationship"):
                tgt = posixpath.normpath(posixpath.join("ppt/slides", rel_el.attrib.get("Target", "")))
                if tgt in names and tgt.startswith("ppt/notesSlides/notesSlide"):
                    note_targets.append(tgt)
        fallback_note = f"ppt/notesSlides/notesSlide{s_num}.xml"
        if fallback_note in names and fallback_note not in note_targets:
            note_targets.append(fallback_note)
        for nt in note_targets:
            nroot = ET.fromstring(_read_zip_member(zf, nt))
            n_lines = []
            for p in _find_all_local(nroot, "p"):
                pt = _clean_text("".join(t.text for t in _find_all_local(p, "t") if t.text)).strip()
                if pt and not pt.isdigit():
                    n_lines.append(pt)
            if n_lines:
                notes_text = "\n".join(n_lines)
                break

        slides_out.append({
            "slide_idx": idx,
            "slide_number": idx + 1,
            "title": title_text,
            "text_boxes": text_boxes,
            "tables": tables,
            "notes": notes_text,
        })

    return {
        "format": "pptx",
        "file_name": path.name,
        "slide_count": len(slides_out),
        "slides": slides_out,
    }


def inspect_office_file(path: Path | str, *, max_rows: int = DEFAULT_XLSX_PREVIEW_ROWS) -> dict[str, Any]:
    """Return structured JSON metadata/content for `.docx`, `.xlsx`, or `.pptx`."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Office file not found: '{p}'")
    ext = p.suffix.lower()
    if ext not in {".docx", ".xlsx", ".pptx"}:
        raise ValueError(f"Unsupported Office format '{ext}'")

    with zipfile.ZipFile(p, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise zipfile.BadZipFile(f"Corrupted archive member '{bad}' in '{p.name}'")
        if ext == ".docx":
            return _inspect_docx(zf, p)
        if ext == ".xlsx":
            return _inspect_xlsx(zf, p, max_rows=max_rows)
        return _inspect_pptx(zf, p)


# ---------------------------------------------------------------------------
# Isolated LibreOffice + pdftoppm Visual Preview
# ---------------------------------------------------------------------------

def _kill_process_group(proc: subprocess.Popen[Any]) -> None:
    if os.name == "nt":
        try:
            proc.kill()
        except OSError:
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
    try:
        proc.wait(timeout=5)
    except subprocess.SubprocessError:
        pass


def _run_with_pg_timeout(cmd: list[str], *, timeout_sec: float) -> tuple[int, str, str, bool]:
    """Run ``cmd`` in its own session/process-group, killing the whole group on timeout."""
    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    try:
        out, err = proc.communicate(timeout=max(0.1, float(timeout_sec)))
        return int(proc.returncode or 0), out or "", err or "", False
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        return -1, "", f"Process timed out after {timeout_sec}s", True


def render_office_preview(
    source_path: Path | str,
    *,
    output_dir: Path | str,
    aid: str = "doc",
    rev: int = 0,
    timeout_sec: float = DEFAULT_PREVIEW_TIMEOUT_SEC,
    max_pages: int = DEFAULT_PREVIEW_MAX_PAGES,
    dpi: int = DEFAULT_PREVIEW_DPI,
    include_inspect: bool = True,
) -> dict[str, Any]:
    """Render an Office artifact to PNG pages via isolated LibreOffice + pdftoppm with ``(aid, rev)`` caching.

    When ``soffice`` or ``pdftoppm`` is missing, returns a non-blocking degraded
    payload containing structured ``inspect`` JSON instead of raising.
    """
    src = Path(source_path)
    if not src.is_file():
        raise FileNotFoundError(f"Office artifact not found: '{src}'")

    rev_i = int(rev)
    cache_dir = Path(output_dir).expanduser().resolve() / aid / f"rev_{rev_i}"
    cache_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = cache_dir / "manifest.json"

    if manifest_path.is_file():
        try:
            cached = json.loads(manifest_path.read_text(encoding="utf-8"))
            if (
                isinstance(cached, dict)
                and cached.get("ok") is True
                and cached.get("aid") == aid
                and int(cached.get("rev", -1)) == rev_i
                and isinstance(cached.get("pages"), list)
                and cached["pages"]
                and all(Path(p).is_file() for p in cached["pages"])
            ):
                return {**cached, "cached": True}
        except (OSError, ValueError):
            pass

    inspect_data = inspect_office_file(src) if include_inspect else None

    soffice = resolve_external_tool("soffice")
    if not soffice:
        return {
            "ok": False,
            "degraded": True,
            "cached": False,
            "reason": "soffice_unavailable",
            "message": "LibreOffice (soffice) 未安装，已降级为结构化 JSON 预览",
            "aid": aid,
            "rev": rev_i,
            "pdf_path": None,
            "pages": [],
            "page_count": 0,
            "inspect": inspect_data,
        }

    with (
        tempfile.TemporaryDirectory(prefix="wctx-soffice-prof-") as prof_dir,
        tempfile.TemporaryDirectory(prefix="wctx-soffice-pdf-") as pdf_tmp_dir,
    ):
        profile_uri = Path(prof_dir).resolve().as_uri()
        soffice_cmd = [
            soffice,
            "--headless",
            "--norestore",
            f"-env:UserInstallation={profile_uri}",
            "--convert-to",
            "pdf",
            "--outdir",
            pdf_tmp_dir,
            str(src),
        ]
        rc, _out, err, timed_out = _run_with_pg_timeout(soffice_cmd, timeout_sec=timeout_sec)
        if timed_out:
            return {
                "ok": False,
                "degraded": True,
                "cached": False,
                "reason": "soffice_timeout",
                "message": f"LibreOffice 转换超时（>{timeout_sec}s），已中止进程组并降级为结构化预览",
                "aid": aid,
                "rev": rev_i,
                "pdf_path": None,
                "pages": [],
                "page_count": 0,
                "inspect": inspect_data,
            }
        pdfs = sorted(Path(pdf_tmp_dir).glob("*.pdf"))
        if rc != 0 or not pdfs:
            return {
                "ok": False,
                "degraded": True,
                "cached": False,
                "reason": "soffice_failed",
                "message": f"LibreOffice 转换失败 (exit={rc}): {err.strip()[:200]}",
                "aid": aid,
                "rev": rev_i,
                "pdf_path": None,
                "pages": [],
                "page_count": 0,
                "inspect": inspect_data,
            }

        cached_pdf = cache_dir / "preview.pdf"
        shutil.copyfile(pdfs[0], cached_pdf)

    pdftoppm = resolve_external_tool("pdftoppm")
    if not pdftoppm:
        return {
            "ok": False,
            "degraded": True,
            "cached": False,
            "reason": "pdftoppm_unavailable",
            "message": "pdftoppm 未安装，已生成 PDF 但无法渲染 PNG 页面，降级为结构化预览",
            "aid": aid,
            "rev": rev_i,
            "pdf_path": str(cached_pdf),
            "pages": [],
            "page_count": 0,
            "inspect": inspect_data,
        }

    # Clear stale PNGs in cache_dir before rendering
    for old_png in cache_dir.glob("page-*.png"):
        old_png.unlink(missing_ok=True)

    ppm_cmd = [
        pdftoppm,
        "-png",
        "-r",
        str(int(dpi)),
        "-f",
        "1",
        "-l",
        str(int(max_pages)),
        str(cached_pdf),
        str(cache_dir / "page"),
    ]
    rc_ppm, _out_ppm, err_ppm, timed_out_ppm = _run_with_pg_timeout(ppm_cmd, timeout_sec=timeout_sec)
    if timed_out_ppm:
        return {
            "ok": False,
            "degraded": True,
            "cached": False,
            "reason": "pdftoppm_timeout",
            "message": f"pdftoppm 渲染超时（>{timeout_sec}s），已中止进程组",
            "aid": aid,
            "rev": rev_i,
            "pdf_path": str(cached_pdf),
            "pages": [],
            "page_count": 0,
            "inspect": inspect_data,
        }

    pages = sorted(cache_dir.glob("page-*.png"))
    if rc_ppm != 0 or not pages:
        return {
            "ok": False,
            "degraded": True,
            "cached": False,
            "reason": "pdftoppm_failed",
            "message": f"pdftoppm 渲染失败 (exit={rc_ppm}): {err_ppm.strip()[:200]}",
            "aid": aid,
            "rev": rev_i,
            "pdf_path": str(cached_pdf),
            "pages": [],
            "page_count": 0,
            "inspect": inspect_data,
        }

    result = {
        "ok": True,
        "degraded": False,
        "cached": False,
        "aid": aid,
        "rev": rev_i,
        "pdf_path": str(cached_pdf),
        "pages": [str(p) for p in pages],
        "page_count": len(pages),
        "inspect": inspect_data,
    }
    atomic_write_json(manifest_path, result, private_mode=True)
    return result
