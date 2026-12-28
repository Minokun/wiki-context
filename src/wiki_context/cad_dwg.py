"""Native ASCII DXF extractor and external-converter DWG bridge for CAD drawings.

- `.dxf` (pure Python stdlib):
  - Rejects Binary DXF cleanly (zero garbage output).
  - Detects `$ACADVER` and `$DWGCODEPAGE` (`ANSI_936` GBK/GB18030, UTF-8, Big5, CP932, CP1252).
  - Decodes `\\M+5XXXX`, `\\U+XXXX`, `%%c`/`%%d`/`%%p`/`%%%`, `\\P`, stacked fractions,
    and strips MTEXT formatting codes.
  - Extracts `INSERT`+`ATTRIB` title-blocks as Markdown tables, per-layer `TEXT`/`MTEXT`/
    `DIMENSION`/`MULTILEADER`/`ACAD_TABLE` annotations sorted top-to-bottom/left-to-right,
    and referenced `BLOCKS` reference text.
- `.dwg`:
  - Identifies AutoCAD version magic (`AC1012`..`AC1032`).
  - Converts via safe `subprocess.run` (never `shell=True`):
    1. `WCTX_DWG_CONVERTER_CMD` template (`{input}`, `{output_dxf}`, `{output_dir}`)
    2. `dwg2dxf` (LibreDWG)
    3. `ODAFileConverter` (ODA File Converter)
  - Delegates converted DXF to `extract_dxf()`.
  - When no converter is installed (or conversion fails), returns `usable=False` with a
    clear actionable install hint and zero binary garbage.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

from .state_lock import resolve_external_tool

_ACAD_VERSIONS: dict[str, str] = {
    "AC1012": "AutoCAD R13",
    "AC1014": "AutoCAD R14",
    "AC1015": "AutoCAD 2000/2002",
    "AC1018": "AutoCAD 2004/2006",
    "AC1021": "AutoCAD 2007/2009",
    "AC1024": "AutoCAD 2010/2012",
    "AC1027": "AutoCAD 2013/2017",
    "AC1032": "AutoCAD 2018+",
}

_DXF_CODEPAGES: dict[str, str] = {
    "ANSI_936": "gb18030",
    "GB2312": "gb18030",
    "GBK": "gb18030",
    "ANSI_950": "big5",
    "ANSI_932": "cp932",
    "ANSI_949": "cp949",
    "ANSI_1250": "cp1250",
    "ANSI_1251": "cp1251",
    "ANSI_1252": "cp1252",
    "UTF-8": "utf-8",
    "UTF8": "utf-8",
}

_MIF_ENCODINGS: dict[str, str] = {
    "1": "cp932",
    "2": "big5",
    "3": "cp949",
    "4": "big5",
    "5": "gb18030",
}

_MIF_RE = re.compile(r"\\M\+([1-5])([0-9A-Fa-f]{4})")
_UNI_RE = re.compile(r"\\[Uu]\+([0-9A-Fa-f]{4})")
_STACK_RE = re.compile(r"\\S([^;^#/]+)[#^/]([^;]+);")
_MTEXT_PARAM_RE = re.compile(r"\\[fFHhCcWwQqTtAaPp][^;]*;")
_MTEXT_SWITCH_RE = re.compile(r"\\[LlOoKk]")
_PCT_SUBS = (
    ("%%%", "\x00PCT\x00"),
    ("%%c", "Ø"),
    ("%%C", "Ø"),
    ("%%d", "°"),
    ("%%D", "°"),
    ("%%p", "±"),
    ("%%P", "±"),
    ("%%u", ""),
    ("%%U", ""),
    ("%%o", ""),
    ("%%O", ""),
)


def _decode_dxf_text(raw: str) -> str:
    if not raw:
        return ""
    s = raw

    def _repl_mif(m: re.Match[str]) -> str:
        enc = _MIF_ENCODINGS.get(m.group(1), "gb18030")
        try:
            return bytes.fromhex(m.group(2)).decode(enc, errors="replace")
        except (ValueError, LookupError):
            return m.group(0)

    s = _MIF_RE.sub(_repl_mif, s)

    def _repl_uni(m: re.Match[str]) -> str:
        try:
            return chr(int(m.group(1), 16))
        except ValueError:
            return m.group(0)

    s = _UNI_RE.sub(_repl_uni, s)

    for src, dst in _PCT_SUBS:
        s = s.replace(src, dst)
    s = s.replace("\x00PCT\x00", "%")

    # Protect escaped braces/backslashes before stripping MTEXT formatting braces
    s = s.replace(r"\\", "\x00BSL\x00").replace(r"\{", "\x00LBR\x00").replace(r"\}", "\x00RBR\x00")
    s = s.replace(r"\P", "\n").replace(r"\p", "\n").replace(r"\~", " ")
    s = _STACK_RE.sub(lambda m: f"{m.group(1).strip()}/{m.group(2).strip()}", s)
    s = _MTEXT_PARAM_RE.sub("", s)
    s = _MTEXT_SWITCH_RE.sub("", s)
    s = s.replace("{", "").replace("}", "")
    s = s.replace("\x00BSL\x00", "\\").replace("\x00LBR\x00", "{").replace("\x00RBR\x00", "}")

    lines = [re.sub(r"[ \t\f\v]+", " ", ln).strip() for ln in s.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


def _detect_dxf_encoding(raw_bytes: bytes) -> tuple[str, str, str]:
    """Return ``(encoding, acad_ver, codepage)`` from raw DXF bytes."""
    head = raw_bytes[:16384].decode("latin-1", errors="ignore")
    lines = [ln.strip() for ln in head.splitlines()]
    acad_ver = ""
    codepage = ""
    for i in range(len(lines) - 2):
        if lines[i] == "$ACADVER" and lines[i + 1] == "1":
            acad_ver = lines[i + 2].upper()
        elif lines[i] == "$DWGCODEPAGE" and lines[i + 1] == "3":
            codepage = lines[i + 2].upper()
        elif lines[i] == "ENDSEC":
            break

    # AutoCAD R2007+ (AC1021+) DXF is UTF-8 by spec, unless file bytes fail UTF-8 decoding
    if acad_ver in {"AC1021", "AC1024", "AC1027", "AC1032"}:
        try:
            raw_bytes.decode("utf-8-sig")
            return "utf-8-sig", acad_ver, codepage
        except UnicodeDecodeError:
            pass

    if codepage in _DXF_CODEPAGES:
        enc = _DXF_CODEPAGES[codepage]
        if enc != "utf-8":
            try:
                raw_bytes.decode("utf-8-sig")
                # Valid UTF-8 with non-ASCII bytes -> prefer UTF-8 (some tools write UTF-8 with stale ANSI_936)
                if any(b >= 0x80 for b in raw_bytes):
                    return "utf-8-sig", acad_ver, codepage
            except UnicodeDecodeError:
                return enc, acad_ver, codepage
        return enc, acad_ver, codepage

    for enc in ("utf-8-sig", "gb18030", "cp1252"):
        try:
            raw_bytes.decode(enc)
            return enc, acad_ver, codepage
        except UnicodeDecodeError:
            continue
    return "utf-8", acad_ver, codepage


def _iter_dxf_pairs(text: str) -> list[tuple[int, str]]:
    lines = text.splitlines()
    pairs: list[tuple[int, str]] = []
    n = len(lines)
    i = 0
    while i + 1 < n:
        code_s = lines[i].strip()
        val = lines[i + 1].rstrip("\r\n")
        i += 2
        try:
            code = int(code_s)
        except ValueError:
            continue
        pairs.append((code, val))
    return pairs


def _fmt_dim_value(val_s: str) -> str:
    try:
        num = float(val_s)
    except ValueError:
        return ""
    if abs(num - round(num)) < 1e-4:
        return str(int(round(num)))
    return f"{num:.2f}".rstrip("0").rstrip(".")


def _safe_float(val_s: str) -> float:
    try:
        return float(val_s)
    except ValueError:
        return 0.0


def _escape_md_cell(val: str) -> str:
    return re.sub(r"\s*\n\s*", " ", val).replace("|", "\\|").strip()


def extract_dxf(
    path: Path | str,
    *,
    display_stem: str | None = None,
    source_method: str = "native-dxf",
    extra_metadata: dict[str, Any] | None = None,
) -> Any:
    """Extract structured Markdown (title-block attributes, layers, dimensions, blocks) from ASCII `.dxf`."""
    from .extract import ExtractedDocument, _effective_chars

    p = Path(path)
    stem = display_stem or p.stem
    try:
        raw_bytes = p.read_bytes()
    except OSError as exc:
        return ExtractedDocument(
            method=source_method,
            markdown="",
            pages=[],
            page_count=0,
            warnings=[f"Failed to read DXF file: {exc}"],
            metadata=dict(extra_metadata or {}),
            usable=False,
        )

    if raw_bytes.startswith(b"AutoCAD Binary DXF"):
        return ExtractedDocument(
            method=source_method,
            markdown="",
            pages=[],
            page_count=0,
            warnings=["Binary DXF is not supported directly; export as ASCII DXF or convert via dwg2dxf/ODA File Converter."],
            metadata={**dict(extra_metadata or {}), "binary_dxf": True},
            usable=False,
        )

    enc, acad_ver, codepage = _detect_dxf_encoding(raw_bytes)
    text = raw_bytes.decode(enc, errors="replace")
    pairs = _iter_dxf_pairs(text)
    if not pairs:
        return ExtractedDocument(
            method=source_method,
            markdown="",
            pages=[],
            page_count=0,
            warnings=["No valid DXF group-code pairs found."],
            metadata=dict(extra_metadata or {}),
            usable=False,
        )

    section = ""
    current_block = ""
    referenced_blocks: set[str] = set()
    block_texts: dict[str, list[str]] = defaultdict(list)
    layer_items: dict[str, list[tuple[float, float, str]]] = defaultdict(list)
    title_block_rows: list[tuple[str, str, str]] = []

    active_insert_block = ""
    active_insert_layer = "0"

    def _emit_entity(
        ent_type: str,
        fields: list[tuple[int, str]],
        *,
        in_block: bool,
    ) -> None:
        nonlocal active_insert_block, active_insert_layer

        if ent_type == "SEQEND":
            active_insert_block = ""
            return

        layer = "0"
        x = 0.0
        y = 0.0
        val_1 = ""
        val_2 = ""
        val_3_chunks: list[str] = []
        val_42 = ""
        val_302_chunks: list[str] = []
        val_304_chunks: list[str] = []

        for code, val in fields:
            sv = val.strip()
            if code == 8 and sv:
                layer = sv
            elif code == 10:
                x = _safe_float(sv)
            elif code == 20:
                y = _safe_float(sv)
            elif code == 1:
                if ent_type == "ACAD_TABLE":
                    t = _decode_dxf_text(val)
                    if t:
                        val_302_chunks.append(t)
                else:
                    val_1 = val
            elif code == 2 and not val_2:
                val_2 = sv
            elif code == 3:
                val_3_chunks.append(val)
            elif code == 42 and not val_42:
                val_42 = sv
            elif code == 302:
                t = _decode_dxf_text(val)
                if t:
                    val_302_chunks.append(t)
            elif code == 304:
                val_304_chunks.append(val)

        if in_block:
            if not current_block or current_block.upper().startswith(("*MODEL_SPACE", "*PAPER_SPACE")):
                return
            extracted_b = ""
            if ent_type == "MTEXT":
                extracted_b = _decode_dxf_text("".join(val_3_chunks) + val_1)
            elif ent_type in {"TEXT", "ATTDEF"}:
                extracted_b = _decode_dxf_text(val_1)
            if extracted_b:
                block_texts[current_block].append(extracted_b)
            return

        if ent_type == "INSERT":
            active_insert_block = val_2
            active_insert_layer = layer
            if val_2:
                referenced_blocks.add(val_2)
            return

        if ent_type == "ATTRIB":
            attr_val = _decode_dxf_text(val_1)
            attr_tag = _decode_dxf_text(val_2)
            if attr_val:
                blk_lbl = active_insert_block or layer
                title_block_rows.append((blk_lbl, attr_tag or "-", attr_val))
            return

        extracted = ""
        if ent_type == "TEXT":
            extracted = _decode_dxf_text(val_1)
        elif ent_type == "MTEXT":
            extracted = _decode_dxf_text("".join(val_3_chunks) + val_1)
        elif ent_type == "DIMENSION":
            meas = _fmt_dim_value(val_42)
            ovr = _decode_dxf_text(val_1)
            if ovr:
                if "<>" in ovr:
                    extracted = ovr.replace("<>", meas) if meas else ovr
                else:
                    extracted = ovr
            elif meas:
                extracted = meas
        elif ent_type in {"MULTILEADER", "MLEADER"}:
            extracted = _decode_dxf_text("".join(val_304_chunks) or val_1)
        elif ent_type == "ACAD_TABLE":
            if val_302_chunks:
                extracted = " | ".join(val_302_chunks)

        if extracted:
            layer_items[layer].append((-round(y, 1), round(x, 1), extracted))

    n = len(pairs)
    idx = 0
    ent_type = ""
    ent_fields: list[tuple[int, str]] = []

    def _flush() -> None:
        nonlocal ent_type, ent_fields
        if ent_type:
            _emit_entity(ent_type, ent_fields, in_block=(section == "BLOCKS"))
            ent_type = ""
            ent_fields = []

    while idx < n:
        code, val = pairs[idx]
        sv = val.strip()
        idx += 1

        if code == 0 and sv == "SECTION":
            _flush()
            if idx < n and pairs[idx][0] == 2:
                section = pairs[idx][1].strip().upper()
                idx += 1
            else:
                section = ""
            continue
        if code == 0 and sv == "ENDSEC":
            _flush()
            section = ""
            current_block = ""
            continue
        if code == 0 and sv == "EOF":
            _flush()
            break

        if section == "HEADER":
            if code == 9 and sv == "$ACADVER" and idx < n and pairs[idx][0] == 1 and not acad_ver:
                acad_ver = pairs[idx][1].strip().upper()
            elif code == 9 and sv == "$DWGCODEPAGE" and idx < n and pairs[idx][0] == 3 and not codepage:
                codepage = pairs[idx][1].strip().upper()
            continue

        if section == "BLOCKS":
            if code == 0:
                _flush()
                if sv == "BLOCK":
                    current_block = ""
                    # Peek block name (group code 2 or 3)
                    j = idx
                    while j < n and pairs[j][0] != 0:
                        if pairs[j][0] == 2 and pairs[j][1].strip():
                            current_block = pairs[j][1].strip()
                            break
                        j += 1
                elif sv == "ENDBLK":
                    current_block = ""
                else:
                    ent_type = sv.upper()
                    ent_fields = []
            elif ent_type:
                ent_fields.append((code, val))
            continue

        if section == "ENTITIES":
            if code == 0:
                _flush()
                ent_type = sv.upper()
                ent_fields = []
            elif ent_type:
                ent_fields.append((code, val))

    _flush()

    ver_label = _ACAD_VERSIONS.get(acad_ver, acad_ver or "未知版本")
    meta = {
        **dict(extra_metadata or {}),
        "acad_ver": acad_ver,
        "acad_version_label": ver_label,
        "codepage": codepage,
        "encoding": enc,
        "layer_count": len(layer_items),
        "title_block_attrs": len(title_block_rows),
    }

    md_parts: list[str] = [
        f"# {stem}（CAD 图纸）",
        f"> 版本：{extra_metadata.get('dwg_version') if extra_metadata and extra_metadata.get('dwg_version') else ver_label} | 图层数：{len(layer_items)} | 图签属性：{len(title_block_rows)} 项",
    ]
    pages: list[dict[str, Any]] = []

    if title_block_rows:
        seen_tb: set[tuple[str, str, str]] = set()
        tb_lines = ["| 块名 | 属性标签 | 内容 |", "| --- | --- | --- |"]
        for blk, tag, val in title_block_rows:
            key = (blk, tag, val)
            if key in seen_tb:
                continue
            seen_tb.add(key)
            tb_lines.append(f"| {_escape_md_cell(blk)} | {_escape_md_cell(tag)} | {_escape_md_cell(val)} |")
        tb_body = "\n".join(tb_lines)
        md_parts.append(f"## 图签与块属性\n\n{tb_body}")
        pages.append({
            "page_num": len(pages),
            "page_label": "图签与块属性",
            "blocks": [{"type": "Text", "content": tb_body, "format": "markdown"}],
        })

    all_emitted_texts: set[str] = {val for _, _, val in title_block_rows}
    if layer_items:
        layer_sections: list[str] = []
        for layer_name in sorted(layer_items):
            entries = sorted(layer_items[layer_name], key=lambda item: (item[0], item[1], item[2]))
            seen_layer: set[str] = set()
            lines: list[str] = []
            for _ny, _nx, txt in entries:
                if txt in seen_layer:
                    continue
                seen_layer.add(txt)
                all_emitted_texts.add(txt)
                if "\n" in txt:
                    lines.append("- " + txt.replace("\n", " / "))
                else:
                    lines.append(f"- {txt}")
            if lines:
                body = "\n".join(lines)
                layer_sections.append(f"### 图层：{layer_name}\n\n{body}")
                pages.append({
                    "page_num": len(pages),
                    "page_label": f"图层：{layer_name}",
                    "blocks": [{"type": "Text", "content": body, "format": "markdown"}],
                })
        if layer_sections:
            md_parts.append("## 图层文字与标注\n\n" + "\n\n".join(layer_sections))

    ref_blk_lines: list[str] = []
    for blk_name in sorted(block_texts):
        if referenced_blocks and blk_name not in referenced_blocks:
            continue
        uniq_b: list[str] = []
        seen_b: set[str] = set()
        for bt in block_texts[blk_name]:
            if bt not in seen_b and bt not in all_emitted_texts:
                seen_b.add(bt)
                uniq_b.append(bt.replace("\n", " / "))
        if uniq_b:
            ref_blk_lines.append(f"- **{blk_name}**：{'；'.join(uniq_b)}")
    if ref_blk_lines:
        blk_body = "\n".join(ref_blk_lines)
        md_parts.append(f"## 块定义参考文本\n\n{blk_body}")
        pages.append({
            "page_num": len(pages),
            "page_label": "块定义参考文本",
            "blocks": [{"type": "Text", "content": blk_body, "format": "markdown"}],
        })

    markdown = "\n\n".join(md_parts).strip() + "\n"
    total_chars = _effective_chars(markdown)
    # Count only extracted content chars (exclude boilerplate header line if no entities existed)
    content_chars = sum(
        _effective_chars(b["content"])
        for pg in pages
        for b in pg.get("blocks", [])
    )
    return ExtractedDocument(
        method=source_method,
        markdown=markdown if content_chars > 0 else "",
        pages=pages,
        page_count=len(pages),
        warnings=[] if content_chars > 0 else ["DXF contains no extractable text, attribute, or dimension entities."],
        metadata=meta,
        text_char_count=total_chars if content_chars > 0 else 0,
        usable=content_chars >= 10,
    )


def _run_custom_dwg_converter(
    cmd_template: str,
    src_dwg: Path,
    out_dxf: Path,
    out_dir: Path,
) -> tuple[Path | None, str]:
    try:
        tokens = shlex.split(cmd_template)
    except ValueError as exc:
        return None, f"Invalid WCTX_DWG_CONVERTER_CMD: {exc}"
    if not tokens:
        return None, "Empty WCTX_DWG_CONVERTER_CMD"
    argv = [
        tok.replace("{input}", str(src_dwg))
        .replace("{output_dxf}", str(out_dxf))
        .replace("{output_dir}", str(out_dir))
        for tok in tokens
    ]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"WCTX_DWG_CONVERTER_CMD failed: {exc}"
    if proc.returncode != 0:
        return None, f"WCTX_DWG_CONVERTER_CMD exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:240]}"
    if out_dxf.is_file() and out_dxf.stat().st_size > 0:
        return out_dxf, ""
    cands = sorted(out_dir.rglob("*.dxf"))
    if cands:
        return cands[0], ""
    return None, "WCTX_DWG_CONVERTER_CMD succeeded but produced no .dxf file"


def extract_dwg(path: Path | str) -> Any:
    """Identify `.dwg` version header, convert to DXF via external converter, and extract text."""
    from .extract import ExtractedDocument

    p = Path(path)
    try:
        with p.open("rb") as fh:
            magic_bytes = fh.read(6)
    except OSError as exc:
        return ExtractedDocument(
            method="dwg-unconverted",
            markdown="",
            pages=[],
            page_count=0,
            warnings=[f"Failed to read .dwg file: {exc}"],
            usable=False,
        )

    magic = magic_bytes.decode("ascii", errors="ignore")
    ver_label = _ACAD_VERSIONS.get(magic)
    if not ver_label:
        return ExtractedDocument(
            method="dwg-unconverted",
            markdown="",
            pages=[],
            page_count=0,
            warnings=[f"Unrecognized .dwg header magic ({magic!r}); expected AutoCAD AC1012-AC1032."],
            metadata={"dwg_magic": magic},
            usable=False,
        )

    custom_cmd = (os.environ.get("WCTX_DWG_CONVERTER_CMD") or "").strip()
    dwg2dxf_bin = resolve_external_tool("dwg2dxf")
    oda_bin = resolve_external_tool("ODAFileConverter")

    if not custom_cmd and not dwg2dxf_bin and not oda_bin:
        return ExtractedDocument(
            method="dwg-unconverted",
            markdown="",
            pages=[],
            page_count=0,
            warnings=[
                f"检测到 {ver_label} (.dwg) 图纸，但未安装 DWG→DXF 转换器，已跳过以避免写入乱码。"
                "请安装 LibreDWG (dwg2dxf) 或 ODA File Converter，或设置环境变量 WCTX_DWG_CONVERTER_CMD。"
                " (No DWG converter found: install LibreDWG `dwg2dxf`, ODA File Converter, or set WCTX_DWG_CONVERTER_CMD.)"
            ],
            metadata={"dwg_magic": magic, "dwg_version": ver_label, "converter_missing": True},
            usable=False,
        )

    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="wctx-dwg-") as td:
        td_path = Path(td)
        out_dir = td_path / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_dxf = out_dir / f"{p.stem}.dxf"

        # 1. Custom converter command
        if custom_cmd:
            dxf_path, err = _run_custom_dwg_converter(custom_cmd, p, out_dxf, out_dir)
            if dxf_path is not None:
                return extract_dxf(
                    dxf_path,
                    display_stem=p.stem,
                    source_method="dwg-via-dxf",
                    extra_metadata={"dwg_magic": magic, "dwg_version": ver_label, "dwg_converter": "custom"},
                )
            errors.append(err)

        # 2. LibreDWG dwg2dxf
        if dwg2dxf_bin:
            try:
                proc = subprocess.run(
                    [dwg2dxf_bin, "-o", str(out_dxf), str(p)],
                    capture_output=True,
                    text=True,
                    timeout=90,
                    check=False,
                )
                if proc.returncode == 0 and out_dxf.is_file() and out_dxf.stat().st_size > 0:
                    return extract_dxf(
                        out_dxf,
                        display_stem=p.stem,
                        source_method="dwg-via-dxf",
                        extra_metadata={"dwg_magic": magic, "dwg_version": ver_label, "dwg_converter": "dwg2dxf"},
                    )
                errors.append(f"dwg2dxf exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:240]}")
            except (OSError, subprocess.TimeoutExpired) as exc:
                errors.append(f"dwg2dxf failed: {exc}")

        # 3. ODA File Converter
        if oda_bin:
            in_dir = td_path / "in"
            in_dir.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(p, in_dir / p.name)
                proc = subprocess.run(
                    [oda_bin, str(in_dir), str(out_dir), "ACAD2018", "DXF", "0", "1"],
                    capture_output=True,
                    text=True,
                    timeout=120,
                    check=False,
                )
                cands = sorted(out_dir.rglob("*.dxf"))
                if proc.returncode == 0 and cands:
                    return extract_dxf(
                        cands[0],
                        display_stem=p.stem,
                        source_method="dwg-via-dxf",
                        extra_metadata={"dwg_magic": magic, "dwg_version": ver_label, "dwg_converter": "ODAFileConverter"},
                    )
                errors.append(f"ODAFileConverter exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:240]}")
            except (OSError, subprocess.TimeoutExpired) as exc:
                errors.append(f"ODAFileConverter failed: {exc}")

    return ExtractedDocument(
        method="dwg-unconverted",
        markdown="",
        pages=[],
        page_count=0,
        warnings=[f"DWG ({ver_label}) conversion failed: {'; '.join(errors)}"],
        metadata={"dwg_magic": magic, "dwg_version": ver_label, "converter_missing": False},
        usable=False,
    )
