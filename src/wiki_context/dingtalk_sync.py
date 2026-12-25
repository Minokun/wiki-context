"""DingTalk Wiki & AI Minutes read-only incremental sync engine for wiki-context.

Pure Python standard library only. Mirrors ``ima_sync.py`` architecture:
- Uses ``DwsReadOnlyRunner`` with strict read-only allowlist & isolated ``DWS_CONFIG_DIR``.
- Writes read-only local mirror files into managed vault ``sources_root``.
- Tracks incremental state & checkpoint in ``.dingtalk_sync_state.json``.
- Strict deletion guard: only removes local mirrors when listing/traversal is
  provably complete (``autoPageComplete=true`` / ``complete=true``) with zero errors.
- Delegates extraction & SQLite FTS5 indexing to ``sync_vault()``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .config import VaultConfig
from .dws_client import DwsError, DwsReadOnlyRunner
from .state_lock import atomic_write_json, atomic_write_text
from .sync import sync_vault
from .telemetry import apply_secret_scrub
from .time_utils import SHANGHAI_TZ, iso_shanghai, parse_iso_shanghai, today_shanghai

SYNC_STATE_FILENAME = ".dingtalk_sync_state.json"
DEFAULT_REQUEST_INTERVAL = 0.2
DEFAULT_MAX_RETRIES = 4
DEFAULT_RETRY_BASE_DELAY = 0.8
DEFAULT_MAX_FOLDER_DEPTH = 12
CHECKPOINT_EVERY = 10

_DOWNLOADABLE_EXTS = frozenset(
    {
        ".pdf",
        ".docx",
        ".doc",
        ".pptx",
        ".ppt",
        ".xlsx",
        ".xls",
        ".md",
        ".txt",
        ".csv",
        ".html",
        ".htm",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
    }
)
_SHEET_EXTS = frozenset({"axls", "sheet"})
_AITABLE_EXTS = frozenset({"able", "base", "bitable", "aitable"})
_NON_TEXT_DOC_EXTS = frozenset({"adraw", "amind", "appt", "aboard", "awb", "aform", "mind", "whiteboard"})
_SUPPORTED_SYNC_EXTS = frozenset({"adoc", "alidoc"}) | _SHEET_EXTS | _AITABLE_EXTS
_TRANSIENT_STUB_PREFIXES = ("读取在线文档失败", "下载附件失败", "拉取在线表格失败", "拉取多维表失败")

MAX_SHEETS_PER_BOOK = 30
MAX_SHEET_COLS = 40
MAX_SHEET_ROWS = 500
MAX_AITABLE_TABLES = 20
MAX_AITABLE_RECORDS = 500
_URL_SCHEME_RE = re.compile(r"^https?://", re.IGNORECASE)


def _sanitize_segment(name: str, fallback: str = "untitled", max_len: int = 80) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "-", str(name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(". -_")
    if not cleaned:
        return fallback
    return cleaned[:max_len].rstrip(". -_") or fallback


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _safe_yaml_str(val: Any) -> str:
    return json.dumps(apply_secret_scrub(str(val or "")), ensure_ascii=False)


def _sanitize_meta_value(val: Any, *, max_len: int, fallback: str = "") -> str:
    txt = str(val or "").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    txt = txt.replace("</wiki_context>", "").replace("[S", "").replace(">", "")
    txt = txt.strip().strip('"').strip("'").strip("*").strip("`").strip()
    txt = re.sub(r"\s+", " ", txt).strip()
    if not txt:
        txt = fallback
    if len(txt) > max_len:
        txt = txt[:max_len].rstrip()
    return txt or fallback


_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(Authorization\s*[:=]\s*)(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._\-]{16,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")
_API_KEY_PREFIX_RES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b"), "[REDACTED:API_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "[REDACTED:TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED:TOKEN]"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b"), "[REDACTED:TOKEN]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED:AWS_KEY]"),
    (re.compile(r"\bLTAI[A-Za-z0-9]{16,24}\b"), "[REDACTED:CLOUD_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"), "[REDACTED:API_KEY]"),
    (re.compile(r"\bwctx1?_[A-Za-z0-9_-]{12,}\b"), "[REDACTED:TOKEN]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{16,}\b"), "[REDACTED:TOKEN]"),
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|secret[_-]?key|access[_-]?key[_-]?secret|client[_-]?secret|"
    r"access[_-]?token|refresh[_-]?token|auth[_-]?token|app[_-]?secret|"
    r"password|passwd|pwd|private[_-]?key)\b(\s*[:=：]\s*)([\"']?)([^\s\"'`,;}\]]{6,})\3"
)
_URL_SECRET_PARAM_RE = re.compile(
    r"(?i)([?&](?:access_token|refresh_token|api_key|apikey|token|secret|client_secret|signature|sig|key)=)"
    r"([^&\s\"'>]{8,})"
)


def redact_sensitive_text(text: str) -> tuple[str, int]:
    """Scrub credentials, tokens, private keys, and secret assignments.

    Deliberately avoids generic Base64 regexes to prevent corrupting non-secret payloads.
    Returns ``(redacted_text, replacement_count)`` and is idempotent.
    """
    if not text:
        return "", 0
    cur = str(text)
    total = 0

    cur, n = _PRIVATE_KEY_BLOCK_RE.subn("[REDACTED:PRIVATE_KEY]", cur)
    total += n
    cur, n = _AUTH_HEADER_RE.subn(r"\1[REDACTED:AUTH_HEADER]", cur)
    total += n
    cur, n = _BEARER_TOKEN_RE.subn(r"\1[REDACTED:TOKEN]", cur)
    total += n
    cur, n = _JWT_RE.subn("[REDACTED:JWT]", cur)
    total += n
    for pat, repl in _API_KEY_PREFIX_RES:
        cur, n = pat.subn(repl, cur)
        total += n

    def _kv_sub(m: re.Match[str]) -> str:
        nonlocal total
        val = m.group(4)
        if val.startswith("[REDACTED:"):
            return m.group(0)
        total += 1
        return f"{m.group(1)}{m.group(2)}{m.group(3)}[REDACTED:SECRET]{m.group(3)}"

    cur = _KV_SECRET_RE.sub(_kv_sub, cur)

    def _url_sub(m: re.Match[str]) -> str:
        nonlocal total
        val = m.group(2)
        if val.startswith("[REDACTED:"):
            return m.group(0)
        total += 1
        return f"{m.group(1)}[REDACTED:TOKEN]"

    cur = _URL_SECRET_PARAM_RE.sub(_url_sub, cur)
    return cur, total


def read_vault_redaction_epoch(vault_dir: Path | str) -> int | None:
    """Read ``redaction_epoch`` from ``vault.json`` / ``.vault.json`` (0 if absent, None if unreadable)."""
    root = Path(vault_dir).expanduser().resolve()
    for cfg_name in ("vault.json", ".vault.json"):
        p = root / cfg_name
        if not p.exists():
            continue
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        try:
            return max(0, int(raw.get("redaction_epoch") or 0))
        except (TypeError, ValueError):
            return None
    return 0


def _check_redaction_epoch(vault_dir: Path, expected_redaction_epoch: int | None) -> bool:
    if expected_redaction_epoch is None:
        return True
    cur = read_vault_redaction_epoch(vault_dir)
    if cur is None:
        return False
    return cur == int(expected_redaction_epoch)


def _aborted_epoch_report(source_type: str, target_key: str, *, expected_epoch: int) -> dict[str, Any]:
    return {
        "ok": False,
        "aborted": True,
        "status": "FAILED",
        "error_category": "conflict",
        "error_reason": "redaction_epoch_changed",
        "retryable": False,
        "source_type": source_type,
        "target_id": target_key,
        "synced_count": 0,
        "skipped_count": 0,
        "deleted_count": 0,
        "stub_count": 0,
        "pending_count": 0,
        "errors": [
            {
                "node_id": target_key,
                "error": f"知识库脱敏版本已变更（expected redaction_epoch={expected_epoch}），已中止写入。",
            }
        ],
        "synced_at": iso_shanghai(),
        "index_report": None,
    }


def _load_state(state_path: Path, *, profile: str, source_type: str, target_id: str) -> dict[str, Any]:
    if state_path.is_file():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("schema_version", 1)
                data["profile"] = profile or str(data.get("profile") or "")
                data["source_type"] = source_type
                data["target_id"] = target_id
                if not isinstance(data.get("items"), dict):
                    data["items"] = {}
                if not isinstance(data.get("stub_items"), list):
                    data["stub_items"] = []
                if not isinstance(data.get("pending_tasks"), list):
                    data["pending_tasks"] = []
                if not isinstance(data.get("checkpoint"), dict):
                    data["checkpoint"] = {}
                return data
        except (OSError, ValueError):
            pass
    return {
        "schema_version": 1,
        "profile": profile,
        "source_type": source_type,
        "target_id": target_id,
        "items": {},
        "stub_items": [],
        "pending_tasks": [],
        "checkpoint": {},
        "last_complete_sync_at": "",
        "last_sync_at": "",
    }


def _save_state(state_path: Path, state: dict[str, Any]) -> None:
    atomic_write_json(state_path, state, private_mode=True)


def _call_with_retry(
    runner: DwsReadOnlyRunner,
    service: str,
    subcommand: str,
    args: list[str],
    *,
    profile: str,
    request_interval: float = DEFAULT_REQUEST_INTERVAL,
    max_retries: int = DEFAULT_MAX_RETRIES,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        if request_interval > 0:
            sleep_fn(request_interval)
        try:
            return runner.run_json(service, subcommand, args, profile=profile)
        except DwsError as exc:
            last_exc = exc
            if not exc.retryable or attempt + 1 >= max_retries:
                raise
            delay = (
                float(exc.retry_after_seconds)
                if exc.retry_after_seconds is not None and exc.retry_after_seconds > 0
                else DEFAULT_RETRY_BASE_DELAY * (2**attempt)
            )
            sleep_fn(min(delay, 30.0))
    assert last_exc is not None
    raise last_exc


def _call_stage_with_retry(
    runner: DwsReadOnlyRunner,
    service: str,
    subcommand: str,
    args_builder: Callable[[str], list[str]],
    *,
    rel_output: str,
    profile: str,
    timeout_sec: int = 180,
    request_interval: float = DEFAULT_REQUEST_INTERVAL,
    max_retries: int = DEFAULT_MAX_RETRIES,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[Any, Path, list[Path]]:
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        if request_interval > 0:
            sleep_fn(request_interval)
        try:
            return runner.run_in_stage_dir(
                service,
                subcommand,
                args_builder,
                rel_output=rel_output,
                profile=profile,
                timeout_sec=timeout_sec,
            )
        except DwsError as exc:
            last_exc = exc
            if not exc.retryable or attempt + 1 >= max_retries:
                raise
            delay = (
                float(exc.retry_after_seconds)
                if exc.retry_after_seconds is not None and exc.retry_after_seconds > 0
                else DEFAULT_RETRY_BASE_DELAY * (2**attempt)
            )
            sleep_fn(min(delay, 30.0))
    assert last_exc is not None
    raise last_exc


def _auth_precheck(runner: DwsReadOnlyRunner, profile: str) -> None:
    if not profile:
        raise DwsError("尚未选定钉钉组织账号（profile）", category="auth", reason="profile_missing")
    status = runner.run_json("auth", "status", [], profile=profile, timeout_sec=20)
    if not isinstance(status, dict):
        raise DwsError("无法读取钉钉登录状态", category="auth", reason="auth_check_failed")
    if status.get("authenticated") is False or status.get("token_valid") is False:
        hint = str(status.get("hint") or "请重新扫码登录钉钉")
        raise DwsError(f"钉钉登录态已失效：{hint}", category="auth", reason="auth_expired", hint=hint)


_CURSOR_KEYS = (
    "next_token",
    "nextToken",
    "nextCursor",
    "next_cursor",
    "nextPageToken",
    "next_page_token",
    "cursor",
)


def _extract_list_and_completeness(payload: Any, list_keys: tuple[str, ...]) -> tuple[list[dict[str, Any]], bool]:
    # Fail-closed: bare lists carry no pagination/completeness metadata.
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)], False
    if not isinstance(payload, dict):
        return [], False
    holders: list[dict[str, Any]] = [payload]
    for container_key in ("data", "result"):
        sub = payload.get(container_key)
        if isinstance(sub, dict):
            holders.append(sub)
    items: list[dict[str, Any]] = []
    found = False
    for holder in holders:
        for k in list_keys:
            val = holder.get(k)
            if isinstance(val, list):
                items = [x for x in val if isinstance(x, dict)]
                found = True
                break
        if found:
            break
    if not found:
        for container_key in ("data", "result"):
            sub = payload.get(container_key)
            if isinstance(sub, list):
                items = [x for x in sub if isinstance(x, dict)]
                break

    # Fail-closed completeness check across ALL holders and their meta/pagination blocks.
    inspect_objs: list[dict[str, Any]] = []
    for holder in holders:
        inspect_objs.append(holder)
        meta = holder.get("meta")
        if isinstance(meta, dict):
            inspect_objs.append(meta)
            pag = meta.get("pagination")
            if isinstance(pag, dict):
                inspect_objs.append(pag)
        h_pag = holder.get("pagination")
        if isinstance(h_pag, dict):
            inspect_objs.append(h_pag)

    explicit_complete = False
    has_blocker = False
    for obj in inspect_objs:
        err_val = obj.get("error")
        if err_val not in (None, False, "", {}, []):
            has_blocker = True
        errcode = obj.get("errcode")
        if errcode not in (None, 0, "0", "", False):
            has_blocker = True
        if obj.get("ok") is False or obj.get("success") is False:
            has_blocker = True
        if obj.get("truncated") is True or obj.get("isTruncated") is True:
            has_blocker = True
        if obj.get("hasMore") is True or obj.get("has_more") is True:
            has_blocker = True
        for ck in _CURSOR_KEYS:
            raw_ck = obj.get(ck)
            if raw_ck is None or isinstance(raw_ck, bool):
                continue
            s_ck = str(raw_ck).strip()
            if s_ck and s_ck != "0":
                has_blocker = True
        if "autoPageComplete" in obj:
            if obj["autoPageComplete"] is True:
                explicit_complete = True
            else:
                has_blocker = True
        if "complete" in obj:
            if obj["complete"] is True:
                explicit_complete = True
            else:
                has_blocker = True

    return items, (explicit_complete and not has_blocker)


def _col_letter(col_idx: int) -> str:
    """Convert 1-based column index to Excel/A1 column letters (1 -> A, 27 -> AA)."""
    n = max(1, int(col_idx))
    chars: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def _col_index(col_letters: str) -> int:
    """Convert Excel/A1 column letters to 1-based index (A -> 1, AA -> 27)."""
    total = 0
    for ch in str(col_letters or "").strip().upper():
        if "A" <= ch <= "Z":
            total = total * 26 + (ord(ch) - ord("A") + 1)
        else:
            break
    return total


def _escape_md_cell(val: Any) -> str:
    """Format a table cell value safely for GFM Markdown tables."""
    txt = _strip_inline_html_wrappers(str("" if val is None else val)).strip()
    if not txt:
        return ""
    txt = txt.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")
    txt = txt.replace("|", "\\|")
    return txt


def _render_gfm_table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    if width == 0:
        return ""
    norm_rows = [r + [""] * (width - len(r)) for r in rows]
    header = norm_rows[0]
    sep = ["---"] * width
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(sep) + " |",
    ]
    for row in norm_rows[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _unwrap_dict_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    for key in ("data", "result"):
        sub = payload.get(key)
        if isinstance(sub, dict):
            return sub
    return payload


def _extract_sheet_cell_value(cell: Any) -> str:
    if isinstance(cell, dict):
        val = cell.get("value")
        if val is None:
            val = cell.get("formattedValue") or cell.get("text") or ""
        return str(val)
    if cell is None:
        return ""
    return str(cell)


def _fetch_sheet_markdown(
    runner: DwsReadOnlyRunner,
    *,
    node_id: str,
    title: str,
    profile: str,
    request_interval: float,
    sleep_fn: Callable[[float], None],
) -> tuple[str, int]:
    """Read a DingTalk online spreadsheet (``axls``) as clean Markdown tables."""
    sheets_payload = _call_with_retry(
        runner,
        "sheet",
        "list",
        ["--node", node_id],
        profile=profile,
        request_interval=request_interval,
        sleep_fn=sleep_fn,
    )
    sheets, _ = _extract_list_and_completeness(sheets_payload, ("sheets", "items", "list"))
    safe_title = apply_secret_scrub(title)
    sections: list[str] = [f"# {safe_title}"]
    total_sheets = len(sheets)
    truncated_sheets = total_sheets > MAX_SHEETS_PER_BOOK
    rendered_sheet_count = 0

    for sh in sheets[:MAX_SHEETS_PER_BOOK]:
        sh_id = str(sh.get("sheetId") or sh.get("id") or "").strip()
        sh_name = str(sh.get("name") or sh.get("title") or sh_id or "工作表").strip()
        if not sh_id:
            continue
        info_payload = _call_with_retry(
            runner,
            "sheet",
            "info",
            ["--node", node_id, "--sheet-id", sh_id],
            profile=profile,
            request_interval=request_interval,
            sleep_fn=sleep_fn,
        )
        info_obj = _unwrap_dict_payload(info_payload)
        ne = info_obj.get("nonEmptyRange") if isinstance(info_obj.get("nonEmptyRange"), dict) else {}
        last_row = 0
        last_col_idx = 0
        if ne:
            try:
                last_row = int(ne.get("lastRow") or 0)
            except (TypeError, ValueError):
                last_row = 0
            raw_lc = str(ne.get("lastColumn") or "").strip()
            if raw_lc:
                last_col_idx = _col_index(raw_lc)
            elif ne.get("range"):
                m = re.search(r":([A-Za-z]+)(\d+)$", str(ne["range"]).strip())
                if m:
                    last_col_idx = _col_index(m.group(1))
                    if last_row <= 0:
                        last_row = int(m.group(2))
        if last_row <= 0 or last_col_idx <= 0:
            continue

        eff_cols = min(last_col_idx, MAX_SHEET_COLS)
        eff_rows = min(last_row, MAX_SHEET_ROWS)
        end_col = _col_letter(eff_cols)
        rows_per_batch = max(20, min(100, 4000 // max(1, eff_cols)))
        all_rows: list[list[str]] = []

        r0 = 1
        while r0 <= eff_rows:
            r1 = min(eff_rows, r0 + rows_per_batch - 1)
            rng_payload = _call_with_retry(
                runner,
                "sheet",
                "range",
                ["read", "--node", node_id, "--sheet-id", sh_id, "--range", f"A{r0}:{end_col}{r1}"],
                profile=profile,
                request_interval=request_interval,
                sleep_fn=sleep_fn,
            )
            rng_obj = _unwrap_dict_payload(rng_payload)
            raw_cells = rng_obj.get("cells") if isinstance(rng_obj.get("cells"), list) else []
            for raw_row in raw_cells:
                if not isinstance(raw_row, list):
                    continue
                vals = [_escape_md_cell(_extract_sheet_cell_value(c)) for c in raw_row[:eff_cols]]
                if any(vals):
                    all_rows.append(vals)
            r0 = r1 + 1

        if not all_rows:
            continue
        rendered_sheet_count += 1
        sec_lines = [f"## 工作表：{apply_secret_scrub(sh_name)}", "", _render_gfm_table(all_rows)]
        notes: list[str] = []
        if last_row > MAX_SHEET_ROWS:
            notes.append(f"原表共 {last_row} 行，已截断保留前 {MAX_SHEET_ROWS} 行")
        if last_col_idx > MAX_SHEET_COLS:
            notes.append(f"原表共 {last_col_idx} 列，已截断保留前 {MAX_SHEET_COLS} 列")
        if notes:
            sec_lines.append("")
            sec_lines.append("> " + "；".join(notes) + "。")
        sections.append("\n".join(sec_lines))

    if truncated_sheets:
        sections.append(f"> 原工作簿共 {total_sheets} 个工作表，已截断保留前 {MAX_SHEETS_PER_BOOK} 个。")
    if rendered_sheet_count == 0:
        sections.append("（空表格）")
    return apply_secret_scrub("\n\n".join(sections)).strip(), rendered_sheet_count


def _format_aitable_cell(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "是" if val else "否"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, str):
        return _strip_inline_html_wrappers(val).strip()
    if isinstance(val, list):
        parts = [_format_aitable_cell(x) for x in val]
        return "、".join(p for p in parts if p)
    if isinstance(val, dict):
        for key in ("name", "text", "title", "label", "value", "displayName"):
            v = val.get(key)
            if v is not None and str(v).strip():
                return _format_aitable_cell(v)
        link = str(val.get("link") or val.get("url") or "").strip()
        if link:
            return link
        return json.dumps(val, ensure_ascii=False)
    return str(val).strip()


def _fetch_aitable_markdown(
    runner: DwsReadOnlyRunner,
    *,
    base_id: str,
    title: str,
    profile: str,
    request_interval: float,
    sleep_fn: Callable[[float], None],
) -> tuple[str, int]:
    """Read a DingTalk AI Table / Base (``able``) as clean Markdown tables or records."""
    base_payload = _call_with_retry(
        runner,
        "aitable",
        "+base-get",
        ["--base-id", base_id],
        profile=profile,
        request_interval=request_interval,
        sleep_fn=sleep_fn,
    )
    base_obj = _unwrap_dict_payload(base_payload)
    tables_raw = base_obj.get("tables") if isinstance(base_obj.get("tables"), list) else []
    tables = [t for t in tables_raw if isinstance(t, dict) and str(t.get("tableId") or "").strip()]
    safe_title = apply_secret_scrub(title)
    sections: list[str] = [f"# {safe_title}"]
    total_tables = len(tables)
    truncated_tables = total_tables > MAX_AITABLE_TABLES
    target_tables = tables[:MAX_AITABLE_TABLES]

    # Fetch field definitions in chunks of 10
    field_map_by_table: dict[str, list[tuple[str, str]]] = {}
    for i in range(0, len(target_tables), 10):
        chunk = target_tables[i : i + 10]
        tids_csv = ",".join(str(t["tableId"]).strip() for t in chunk)
        try:
            tbl_payload = _call_with_retry(
                runner,
                "aitable",
                "table",
                ["list", "--base-id", base_id, "--table-ids", tids_csv],
                profile=profile,
                request_interval=request_interval,
                sleep_fn=sleep_fn,
            )
            tbl_obj = _unwrap_dict_payload(tbl_payload)
            tbl_list = tbl_obj.get("tables") if isinstance(tbl_obj.get("tables"), list) else []
            for tdef in tbl_list:
                if not isinstance(tdef, dict):
                    continue
                tid = str(tdef.get("tableId") or "").strip()
                if not tid:
                    continue
                flds: list[tuple[str, str]] = []
                for f in (tdef.get("fields") or []):
                    if isinstance(f, dict) and str(f.get("fieldId") or "").strip():
                        fid = str(f["fieldId"]).strip()
                        fname = str(f.get("fieldName") or f.get("name") or fid).strip()
                        flds.append((fid, fname))
                field_map_by_table[tid] = flds
        except DwsError:
            pass

    rendered_table_count = 0
    for tmeta in target_tables:
        tid = str(tmeta["tableId"]).strip()
        tname = str(tmeta.get("tableName") or tmeta.get("name") or tid).strip()
        fields = list(field_map_by_table.get(tid) or [])
        known_fids = {fid for fid, _ in fields}

        records: list[dict[str, Any]] = []
        cursor = ""
        has_more = False
        while len(records) < MAX_AITABLE_RECORDS:
            rec_args = ["list", "--base-id", base_id, "--table-id", tid, "--limit", "100"]
            if cursor:
                rec_args.extend(["--cursor", cursor])
            rec_payload = _call_with_retry(
                runner,
                "aitable",
                "record",
                rec_args,
                profile=profile,
                request_interval=request_interval,
                sleep_fn=sleep_fn,
            )
            rec_obj = _unwrap_dict_payload(rec_payload)
            batch = rec_obj.get("records") if isinstance(rec_obj.get("records"), list) else []
            for r in batch:
                if isinstance(r, dict):
                    records.append(r)
                    if len(records) >= MAX_AITABLE_RECORDS:
                        break
            next_cur = str(rec_obj.get("nextCursor") or rec_obj.get("cursor") or "").strip()
            if not next_cur and isinstance(rec_payload, dict):
                pag = (rec_payload.get("meta") or {}).get("pagination") if isinstance(rec_payload.get("meta"), dict) else {}
                if isinstance(pag, dict):
                    next_cur = str(pag.get("nextCursor") or pag.get("next_token") or "").strip()
            if next_cur and len(records) < MAX_AITABLE_RECORDS and next_cur != cursor:
                cursor = next_cur
            else:
                has_more = bool(next_cur)
                break

        if not records:
            continue

        # Ensure any extra field IDs present in cells appear as fallback columns
        for rec in records:
            cells = rec.get("cells") if isinstance(rec.get("cells"), dict) else {}
            for fid in cells:
                if fid not in known_fids:
                    known_fids.add(fid)
                    fields.append((fid, fid))

        row_dicts: list[list[tuple[str, str]]] = []
        max_cell_len = 0
        has_multiline = False
        for rec in records:
            cells = rec.get("cells") if isinstance(rec.get("cells"), dict) else {}
            pairs: list[tuple[str, str]] = []
            any_val = False
            for fid, fname in fields:
                fval = _format_aitable_cell(cells.get(fid))
                if fval:
                    any_val = True
                    max_cell_len = max(max_cell_len, len(fval))
                    if "\n" in fval:
                        has_multiline = True
                pairs.append((fname, fval))
            if any_val:
                row_dicts.append(pairs)

        if not row_dicts:
            continue
        rendered_table_count += 1
        use_table = len(fields) <= 12 and max_cell_len <= 120 and not has_multiline
        if use_table:
            tbl_rows = [[_escape_md_cell(fname) for _, fname in fields]]
            for pairs in row_dicts:
                tbl_rows.append([_escape_md_cell(v) for _, v in pairs])
            body_txt = _render_gfm_table(tbl_rows)
        else:
            rec_blocks: list[str] = []
            for idx, pairs in enumerate(row_dicts, start=1):
                lines = [f"### 记录 {idx}"]
                for fname, fval in pairs:
                    if fval:
                        lines.append(f"- **{apply_secret_scrub(fname)}**：{fval}")
                rec_blocks.append("\n".join(lines))
            body_txt = "\n\n".join(rec_blocks)

        sec_lines = [f"## 数据表：{apply_secret_scrub(tname)}", "", body_txt]
        if has_more:
            sec_lines.append("")
            sec_lines.append(f"> 原数据表记录超过 {MAX_AITABLE_RECORDS} 条，已截断保留前 {MAX_AITABLE_RECORDS} 条。")
        sections.append("\n".join(sec_lines))

    if truncated_tables:
        sections.append(f"> 原多维表共 {total_tables} 张数据表，已截断保留前 {MAX_AITABLE_TABLES} 张。")
    if rendered_table_count == 0:
        sections.append("（空多维表）")
    return apply_secret_scrub("\n\n".join(sections)).strip(), rendered_table_count


def _write_stub_markdown(
    dest: Path,
    *,
    title: str,
    node_id: str,
    doc_type: str,
    url: str,
    reason: str,
    profile: str,
) -> str:
    body = (
        "---\n"
        f"title: {_safe_yaml_str(title)}\n"
        "source_type: dingtalk_wiki_stub\n"
        f"node_id: {_safe_yaml_str(node_id)}\n"
        f"doc_type: {_safe_yaml_str(doc_type)}\n"
        f"profile: {_safe_yaml_str(profile)}\n"
        f"url: {_safe_yaml_str(url)}\n"
        f"reason: {_safe_yaml_str(reason)}\n"
        "stub: true\n"
        "---\n\n"
        f"# {apply_secret_scrub(title)}\n\n"
        f"> 该节点暂不支持离线全文同步（类型：`{doc_type or 'unknown'}`；原因：{apply_secret_scrub(reason)}）。\n"
    )
    if url and _URL_SCHEME_RE.match(url):
        body += f"\n原始链接：{apply_secret_scrub(url)}\n"
    atomic_write_text(dest, body)
    return _sha256_text(body)


def _extract_jsonml_text(node: Any) -> str:
    """Best-effort plain text extraction from DingTalk jsonml outline/body structures."""
    chunks: list[str] = []

    def _walk(cur: Any) -> None:
        if isinstance(cur, str):
            txt = cur.strip()
            if txt:
                chunks.append(txt)
        elif isinstance(cur, list):
            if not cur:
                return
            # Skip jsonml tag name at index 0 and optional attributes dict at index 1
            start_idx = 1 if isinstance(cur[0], str) else 0
            if start_idx < len(cur) and isinstance(cur[start_idx], dict):
                start_idx += 1
            for item in cur[start_idx:]:
                _walk(item)
        elif isinstance(cur, dict):
            for key in ("markdown", "text", "title", "children"):
                if key in cur:
                    _walk(cur[key])

    _walk(node)
    return "\n\n".join(chunks).strip()


_INLINE_HTML_WRAPPER_RE = re.compile(r"</?(?:span|font)(?:\s+[^>]*)?>", re.IGNORECASE)
_FENCE_LINE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")


def _strip_inline_html_wrappers(text: str) -> str:
    """Strip inline ``<span>`` / ``<font>`` style wrappers outside fenced code blocks.

    Preserves ``<br>`` (commonly used inside Markdown table cells) and all content
    inside fenced code blocks.
    """
    if not text or ("<span" not in text.lower() and "<font" not in text.lower()):
        return text
    out_lines: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in text.splitlines(keepends=True):
        m = _FENCE_LINE_RE.match(line)
        if m:
            tok = m.group(1)
            if not fence_char:
                fence_char = tok[0]
                fence_len = len(tok)
            elif tok[0] == fence_char and len(tok) >= fence_len:
                fence_char = ""
                fence_len = 0
            out_lines.append(line)
            continue
        if fence_char:
            out_lines.append(line)
        else:
            out_lines.append(_INLINE_HTML_WRAPPER_RE.sub("", line))
    return "".join(out_lines)


def _extract_doc_markdown(payload: Any, _depth: int = 0) -> str:
    if isinstance(payload, str):
        return _strip_inline_html_wrappers(payload) if payload.strip() else ""
    if not isinstance(payload, dict) or _depth > 4:
        return ""
    for key in ("markdown", "content", "body", "text"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return _strip_inline_html_wrappers(val)
    for container_key in ("content", "data", "result", "document", "doc"):
        sub = payload.get(container_key)
        if isinstance(sub, dict):
            found = _extract_doc_markdown(sub, _depth + 1)
            if found:
                return found
    if "jsonml" in payload:
        return _strip_inline_html_wrappers(_extract_jsonml_text(payload.get("jsonml")))
    return ""


def _unwrap_dlink_node(meta: Any) -> dict[str, Any] | None:
    if not isinstance(meta, dict):
        return None
    cur: dict[str, Any] = meta
    for key in ("data", "result"):
        sub = cur.get(key)
        if isinstance(sub, dict):
            cur = sub
            break
    node_val = cur.get("node")
    if isinstance(node_val, dict):
        return node_val
    return cur


def _resolve_dlink_target(
    runner: DwsReadOnlyRunner,
    node: dict[str, Any],
    *,
    profile: str,
    max_depth: int,
    request_interval: float,
    sleep_fn: Callable[[float], None],
) -> tuple[dict[str, Any] | None, str]:
    """Follow ``dlink`` nodes hop-by-hop with cycle protection."""
    seen: set[str] = set()
    cur = dict(node)
    for _ in range(max_depth):
        nid = str(cur.get("nodeId") or cur.get("dentryUuid") or cur.get("id") or "").strip()
        if not nid:
            return None, "快捷方式缺少 nodeId"
        if nid in seen:
            return None, f"检测到快捷方式循环引用（{nid}）"
        seen.add(nid)
        ext = str(cur.get("extension") or cur.get("type") or "").strip().lower()
        if ext != "dlink":
            return cur, ""
        link_info = cur.get("linkSourceInfo") if isinstance(cur.get("linkSourceInfo"), dict) else {}
        target_id = str(link_info.get("nodeId") or "").strip()
        if not target_id:
            # Try fetching node metadata once
            meta = _call_with_retry(
                runner,
                "wiki",
                "+node-get",
                ["--node", nid],
                profile=profile,
                request_interval=request_interval,
                sleep_fn=sleep_fn,
            )
            node_obj = _unwrap_dlink_node(meta)
            if isinstance(node_obj, dict):
                link_info = node_obj.get("linkSourceInfo") if isinstance(node_obj.get("linkSourceInfo"), dict) else {}
                target_id = str(link_info.get("nodeId") or "").strip()
        if not target_id:
            return None, "快捷方式未提供目标节点"
        if target_id in seen:
            return None, f"检测到快捷方式循环引用（{target_id}）"
        next_meta = _call_with_retry(
            runner,
            "wiki",
            "+node-get",
            ["--node", target_id],
            profile=profile,
            request_interval=request_interval,
            sleep_fn=sleep_fn,
        )
        next_node = _unwrap_dlink_node(next_meta)
        if not isinstance(next_node, dict):
            return None, "无法解析快捷方式目标节点元数据"
        cur = next_node
    return None, f"快捷方式嵌套超过上限（{max_depth} 层）"


def _prune_deleted_mirrors(
    sources_root: Path,
    state_items: dict[str, Any],
    seen_ids: set[str],
) -> int:
    removed = 0
    to_drop = [k for k in list(state_items.keys()) if k not in seen_ids]
    root_resolved = sources_root.resolve()
    for key in to_drop:
        rec = state_items.get(key)
        rel_p = str((rec or {}).get("rel_path") or "").strip() if isinstance(rec, dict) else ""
        if rel_p:
            raw_target = sources_root / rel_p
            try:
                if raw_target.is_symlink():
                    continue
                target = raw_target.resolve()
                target.relative_to(root_resolved)
                if target.is_file():
                    target.unlink(missing_ok=True)
                    removed += 1
            except (ValueError, OSError):
                pass
        state_items.pop(key, None)
    return removed


def sync_dingtalk_wiki_to_vault(
    runner: DwsReadOnlyRunner,
    *,
    profile: str,
    workspace_id: str,
    workspace_name: str,
    vault_dir: Path,
    config_dir: Path | None = None,
    force: bool = False,
    sensitive: bool = False,
    expected_redaction_epoch: int | None = None,
    request_interval: float = DEFAULT_REQUEST_INTERVAL,
    max_depth: int = DEFAULT_MAX_FOLDER_DEPTH,
    sleep_fn: Callable[[float], None] = time.sleep,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    skip_vault_index: bool = False,
) -> dict[str, Any]:
    """Incrementally mirror a DingTalk Wiki space into a managed read-only local vault."""
    _auth_precheck(runner, profile)

    vdir = Path(vault_dir).expanduser().resolve()
    if not _check_redaction_epoch(vdir, expected_redaction_epoch):
        return _aborted_epoch_report("dingtalk_wiki", workspace_id, expected_epoch=int(expected_redaction_epoch or 0))
    cfg = VaultConfig.load(vdir)
    sources_root = cfg.sources_root
    sources_root.mkdir(parents=True, exist_ok=True)
    state_path = vdir / SYNC_STATE_FILENAME
    state = _load_state(
        state_path,
        profile=profile,
        source_type="dingtalk_wiki",
        target_id=workspace_id,
    )
    items_map: dict[str, Any] = state["items"]
    had_prior_synced = any(
        isinstance(v, dict) and v.get("status") == "synced" and v.get("rel_path")
        for v in items_map.values()
    )
    stub_items: list[dict[str, Any]] = []
    traversal_errors: list[dict[str, str]] = []
    traversal_complete = True

    def _emit(payload: dict[str, Any]) -> None:
        if on_progress is None:
            return
        try:
            on_progress(payload)
        except Exception:
            pass

    discovered_files: list[tuple[str, dict[str, Any]]] = []  # (rel_dir, node)
    visited_folders: set[str] = set()
    visited_nodes: set[str] = set()

    def _walk(folder_id: str, rel_dir: str, depth: int) -> None:
        nonlocal traversal_complete
        if depth > max_depth:
            traversal_complete = False
            traversal_errors.append({"node_id": folder_id, "error": f"目录层级超过上限 ({max_depth})"})
            return
        if folder_id:
            if folder_id in visited_folders:
                return
            visited_folders.add(folder_id)

        cmd_args = ["--workspace", workspace_id, "--page-all"]
        if folder_id:
            cmd_args.extend(["--folder", folder_id])
        try:
            payload = _call_with_retry(
                runner,
                "wiki",
                "+node-list",
                cmd_args,
                profile=profile,
                request_interval=request_interval,
                sleep_fn=sleep_fn,
            )
        except Exception as exc:
            traversal_complete = False
            traversal_errors.append({"node_id": folder_id or workspace_id, "error": apply_secret_scrub(str(exc))})
            return

        nodes, complete = _extract_list_and_completeness(payload, ("nodes", "items", "entries"))
        if not complete:
            traversal_complete = False
        for node in nodes:
            nid = str(node.get("nodeId") or node.get("dentryUuid") or node.get("id") or "").strip()
            if not nid or nid in visited_nodes:
                continue
            visited_nodes.add(nid)
            name = _sanitize_segment(str(node.get("name") or node.get("title") or nid))
            ntype = str(node.get("type") or "").strip().lower()
            ext = str(node.get("extension") or "").strip().lower()
            if ntype == "folder" or ext == "folder" or bool(node.get("isFolder")):
                sub_dir = f"{rel_dir}/{name}" if rel_dir else name
                _walk(nid, sub_dir, depth + 1)
            else:
                discovered_files.append((rel_dir, node))
        _emit({"phase": "listing", "done": len(discovered_files), "total": 0, "current": rel_dir or workspace_name or workspace_id})

    _emit({"phase": "listing", "done": 0, "total": 0, "current": workspace_name or workspace_id})
    _walk("", "", 0)

    seen_ids: set[str] = set()
    synced_count = 0
    skipped_count = 0
    download_errors: list[dict[str, str]] = []
    processed = 0

    _emit({"phase": "fetching", "done": 0, "total": len(discovered_files), "synced": 0, "current": ""})

    for idx, (rel_dir, raw_node) in enumerate(discovered_files, start=1):
        if not _check_redaction_epoch(vdir, expected_redaction_epoch):
            return _aborted_epoch_report("dingtalk_wiki", workspace_id, expected_epoch=int(expected_redaction_epoch or 0))
        orig_nid = str(raw_node.get("nodeId") or raw_node.get("dentryUuid") or raw_node.get("id") or "").strip()
        seen_ids.add(orig_nid)
        title = str(raw_node.get("name") or raw_node.get("title") or orig_nid).strip()
        _emit(
            {
                "phase": "fetching",
                "done": idx - 1,
                "total": len(discovered_files),
                "synced": synced_count,
                "current": title,
            }
        )
        updated_at = str(
            raw_node.get("updateTime")
            or raw_node.get("modifiedTime")
            or raw_node.get("updatedAt")
            or raw_node.get("gmtModified")
            or ""
        ).strip()
        prev = items_map.get(orig_nid) if isinstance(items_map.get(orig_nid), dict) else None
        ext_raw = str(raw_node.get("extension") or raw_node.get("type") or "").strip().lower()
        if not force and prev and prev.get("updated_at") == updated_at and updated_at:
            rel_prev = str(prev.get("rel_path") or "")
            kind_prev = str(prev.get("kind") or "")
            is_stub_prev = prev.get("status") == "stub" or kind_prev == "stub"
            prev_reason = str(prev.get("reason") or "")
            prev_reason_low = prev_reason.lower()
            should_retry_stub = is_stub_prev and (
                prev.get("retryable") is True
                or prev_reason.startswith(_TRANSIENT_STUB_PREFIXES)
                or ext_raw in _SUPPORTED_SYNC_EXTS
                or (
                    ext_raw == "dlink"
                    and any(k in prev_reason_low for k in ("axls", "able", "sheet", "base", "bitable", "aitable"))
                )
            )
            has_body = kind_prev != "adoc" or int(prev.get("body_len") or 0) > 0
            if not should_retry_stub and rel_prev and has_body and (sources_root / rel_prev).is_file():
                if is_stub_prev:
                    stub_items.append({"node_id": orig_nid, "title": title, "reason": prev_reason})
                skipped_count += 1
                continue

        target_node: dict[str, Any] | None = raw_node
        dlink_err = ""
        if ext_raw == "dlink":
            try:
                target_node, dlink_err = _resolve_dlink_target(
                    runner,
                    raw_node,
                    profile=profile,
                    max_depth=max_depth,
                    request_interval=request_interval,
                    sleep_fn=sleep_fn,
                )
            except Exception as exc:
                target_node = None
                dlink_err = apply_secret_scrub(str(exc))

        safe_base = f"{_sanitize_segment(title, fallback=orig_nid[:12])}__{orig_nid[:10]}"
        base_dir = (sources_root / rel_dir) if rel_dir else sources_root
        base_dir.mkdir(parents=True, exist_ok=True)
        orig_url = str(
            raw_node.get("url") or raw_node.get("docUrl") or raw_node.get("documentUrl") or ""
        ).strip()

        if target_node is None:
            rel_path = f"{rel_dir}/{safe_base}.md" if rel_dir else f"{safe_base}.md"
            digest = _write_stub_markdown(
                sources_root / rel_path,
                title=title,
                node_id=orig_nid,
                doc_type="dlink",
                url=orig_url,
                reason=dlink_err or "快捷方式无法解析",
                profile=profile,
            )
            items_map[orig_nid] = {
                "rel_path": rel_path,
                "hash": digest,
                "updated_at": updated_at,
                "kind": "stub",
                "status": "stub",
                "reason": dlink_err,
                "retryable": True,
            }
            stub_items.append({"node_id": orig_nid, "title": title, "reason": dlink_err})
        else:
            t_nid = str(target_node.get("nodeId") or target_node.get("dentryUuid") or orig_nid).strip()
            t_ext = str(target_node.get("extension") or target_node.get("type") or "").strip().lower()
            t_url = str(
                target_node.get("url") or target_node.get("docUrl") or target_node.get("documentUrl") or orig_url
            ).strip()
            dot_ext = f".{t_ext}" if t_ext and not t_ext.startswith(".") else t_ext

            if t_ext in {"adoc", "alidoc", ""} or (t_ext == "file" and Path(title).suffix.lower() == ".md"):
                try:
                    doc_payload = _call_with_retry(
                        runner,
                        "doc",
                        "+fetch",
                        ["--node", t_nid, "--scope", "full"],
                        profile=profile,
                        request_interval=request_interval,
                        sleep_fn=sleep_fn,
                    )
                    md_body = apply_secret_scrub(_extract_doc_markdown(doc_payload)).strip()
                    safe_title = apply_secret_scrub(title)
                    if sensitive:
                        md_body, _ = redact_sensitive_text(md_body)
                        safe_title, _ = redact_sensitive_text(safe_title)
                    if md_body:
                        rendered_body = md_body if md_body.startswith("# ") else f"# {safe_title}\n\n{md_body}"
                    else:
                        rendered_body = f"# {safe_title}\n\n（空文档）"
                    rel_path = f"{rel_dir}/{safe_base}.md" if rel_dir else f"{safe_base}.md"
                    full_md = (
                        "---\n"
                        f"title: {_safe_yaml_str(safe_title)}\n"
                        "source_type: dingtalk_wiki\n"
                        f"workspace_id: {_safe_yaml_str(workspace_id)}\n"
                        f"node_id: {_safe_yaml_str(orig_nid)}\n"
                        f"profile: {_safe_yaml_str(profile)}\n"
                        f"updated_at: {_safe_yaml_str(updated_at)}\n"
                        f"url: {_safe_yaml_str(t_url)}\n"
                        "---\n\n"
                        f"{rendered_body}\n"
                    )
                    if not _check_redaction_epoch(vdir, expected_redaction_epoch):
                        return _aborted_epoch_report(
                            "dingtalk_wiki", workspace_id, expected_epoch=int(expected_redaction_epoch or 0)
                        )
                    atomic_write_text(sources_root / rel_path, full_md)
                    items_map[orig_nid] = {
                        "rel_path": rel_path,
                        "hash": _sha256_text(full_md),
                        "updated_at": updated_at,
                        "kind": "adoc",
                        "status": "synced",
                        "body_len": len(md_body),
                        "retryable": False,
                    }
                    synced_count += 1
                except DwsError as exc:
                    rel_path = f"{rel_dir}/{safe_base}.md" if rel_dir else f"{safe_base}.md"
                    reason = f"读取在线文档失败: {exc}"
                    digest = _write_stub_markdown(
                        sources_root / rel_path,
                        title=title,
                        node_id=orig_nid,
                        doc_type=t_ext or "adoc",
                        url=t_url,
                        reason=reason,
                        profile=profile,
                    )
                    items_map[orig_nid] = {
                        "rel_path": rel_path,
                        "hash": digest,
                        "updated_at": updated_at,
                        "kind": "stub",
                        "status": "stub",
                        "reason": reason,
                        "retryable": True,
                    }
                    stub_items.append({"node_id": orig_nid, "title": title, "reason": reason})
                    download_errors.append({"node_id": orig_nid, "error": str(exc)})
            elif t_ext in _SHEET_EXTS:
                rel_path = f"{rel_dir}/{safe_base}.md" if rel_dir else f"{safe_base}.md"
                try:
                    rendered_body, sheet_cnt = _fetch_sheet_markdown(
                        runner,
                        node_id=t_nid,
                        title=title,
                        profile=profile,
                        request_interval=request_interval,
                        sleep_fn=sleep_fn,
                    )
                    safe_sheet_title = title
                    if sensitive:
                        rendered_body, _ = redact_sensitive_text(rendered_body)
                        safe_sheet_title, _ = redact_sensitive_text(safe_sheet_title)
                    full_md = (
                        "---\n"
                        f"title: {_safe_yaml_str(safe_sheet_title)}\n"
                        "source_type: dingtalk_sheet\n"
                        f"workspace_id: {_safe_yaml_str(workspace_id)}\n"
                        f"node_id: {_safe_yaml_str(orig_nid)}\n"
                        f"profile: {_safe_yaml_str(profile)}\n"
                        f"updated_at: {_safe_yaml_str(updated_at)}\n"
                        f"url: {_safe_yaml_str(t_url)}\n"
                        f"sheets: {sheet_cnt}\n"
                        "---\n\n"
                        f"{rendered_body}\n"
                    )
                    dest_sheet = sources_root / rel_path
                    if not _check_redaction_epoch(vdir, expected_redaction_epoch):
                        return _aborted_epoch_report(
                            "dingtalk_wiki", workspace_id, expected_epoch=int(expected_redaction_epoch or 0)
                        )
                    atomic_write_text(dest_sheet, full_md)
                    items_map[orig_nid] = {
                        "rel_path": rel_path,
                        "hash": _sha256_text(full_md),
                        "updated_at": updated_at,
                        "kind": "axls",
                        "status": "synced",
                        "body_len": len(rendered_body),
                        "retryable": False,
                    }
                    synced_count += 1
                except DwsError as exc:
                    reason = f"拉取在线表格失败: {exc}"
                    digest = _write_stub_markdown(
                        sources_root / rel_path,
                        title=title,
                        node_id=orig_nid,
                        doc_type=t_ext,
                        url=t_url,
                        reason=reason,
                        profile=profile,
                    )
                    items_map[orig_nid] = {
                        "rel_path": rel_path,
                        "hash": digest,
                        "updated_at": updated_at,
                        "kind": "stub",
                        "status": "stub",
                        "reason": reason,
                        "retryable": True,
                    }
                    stub_items.append({"node_id": orig_nid, "title": title, "reason": reason})
                    download_errors.append({"node_id": orig_nid, "error": str(exc)})
            elif t_ext in _AITABLE_EXTS:
                rel_path = f"{rel_dir}/{safe_base}.md" if rel_dir else f"{safe_base}.md"
                try:
                    rendered_body, table_cnt = _fetch_aitable_markdown(
                        runner,
                        base_id=t_nid,
                        title=title,
                        profile=profile,
                        request_interval=request_interval,
                        sleep_fn=sleep_fn,
                    )
                    safe_tbl_title = title
                    if sensitive:
                        rendered_body, _ = redact_sensitive_text(rendered_body)
                        safe_tbl_title, _ = redact_sensitive_text(safe_tbl_title)
                    full_md = (
                        "---\n"
                        f"title: {_safe_yaml_str(safe_tbl_title)}\n"
                        "source_type: dingtalk_aitable\n"
                        f"workspace_id: {_safe_yaml_str(workspace_id)}\n"
                        f"node_id: {_safe_yaml_str(orig_nid)}\n"
                        f"profile: {_safe_yaml_str(profile)}\n"
                        f"updated_at: {_safe_yaml_str(updated_at)}\n"
                        f"url: {_safe_yaml_str(t_url)}\n"
                        f"tables: {table_cnt}\n"
                        "---\n\n"
                        f"{rendered_body}\n"
                    )
                    dest_tbl = sources_root / rel_path
                    if not _check_redaction_epoch(vdir, expected_redaction_epoch):
                        return _aborted_epoch_report(
                            "dingtalk_wiki", workspace_id, expected_epoch=int(expected_redaction_epoch or 0)
                        )
                    atomic_write_text(dest_tbl, full_md)
                    items_map[orig_nid] = {
                        "rel_path": rel_path,
                        "hash": _sha256_text(full_md),
                        "updated_at": updated_at,
                        "kind": "able",
                        "status": "synced",
                        "body_len": len(rendered_body),
                        "retryable": False,
                    }
                    synced_count += 1
                except DwsError as exc:
                    reason = f"拉取多维表失败: {exc}"
                    digest = _write_stub_markdown(
                        sources_root / rel_path,
                        title=title,
                        node_id=orig_nid,
                        doc_type=t_ext,
                        url=t_url,
                        reason=reason,
                        profile=profile,
                    )
                    items_map[orig_nid] = {
                        "rel_path": rel_path,
                        "hash": digest,
                        "updated_at": updated_at,
                        "kind": "stub",
                        "status": "stub",
                        "reason": reason,
                        "retryable": True,
                    }
                    stub_items.append({"node_id": orig_nid, "title": title, "reason": reason})
                    download_errors.append({"node_id": orig_nid, "error": str(exc)})
            elif t_ext in _NON_TEXT_DOC_EXTS:
                rel_path = f"{rel_dir}/{safe_base}.md" if rel_dir else f"{safe_base}.md"
                reason = f"一期暂不离线导出 {t_ext} 类型节点"
                digest = _write_stub_markdown(
                    sources_root / rel_path,
                    title=title,
                    node_id=orig_nid,
                    doc_type=t_ext,
                    url=t_url,
                    reason=reason,
                    profile=profile,
                )
                items_map[orig_nid] = {
                    "rel_path": rel_path,
                    "hash": digest,
                    "updated_at": updated_at,
                    "kind": "stub",
                    "status": "stub",
                    "reason": reason,
                    "retryable": False,
                }
                stub_items.append({"node_id": orig_nid, "title": title, "reason": reason})
            elif dot_ext in _DOWNLOADABLE_EXTS or Path(title).suffix.lower() in _DOWNLOADABLE_EXTS:
                use_ext = dot_ext if dot_ext in _DOWNLOADABLE_EXTS else Path(title).suffix.lower()
                rel_path = f"{rel_dir}/{safe_base}{use_ext}" if rel_dir else f"{safe_base}{use_ext}"
                stage_dir: Path | None = None
                try:
                    dl_args_fn = lambda rel, _nid=t_nid: ["--node", _nid, "--output", rel]
                    _res, stage_dir, files = _call_stage_with_retry(
                        runner,
                        "drive",
                        "+download",
                        dl_args_fn,
                        rel_output=f"downloads/item{use_ext}",
                        profile=profile,
                        timeout_sec=180,
                        request_interval=request_interval,
                        sleep_fn=sleep_fn,
                    )
                    if not files:
                        raise DwsError("下载完成但未产生本地文件", category="internal")
                    if not _check_redaction_epoch(vdir, expected_redaction_epoch):
                        return _aborted_epoch_report(
                            "dingtalk_wiki", workspace_id, expected_epoch=int(expected_redaction_epoch or 0)
                        )
                    dest_file = sources_root / rel_path
                    dest_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(files[0]), str(dest_file))
                    if isinstance(prev, dict):
                        old_rel = str(prev.get("rel_path") or "").strip()
                        if old_rel and old_rel != rel_path:
                            old_p = sources_root / old_rel
                            try:
                                if not old_p.is_symlink():
                                    old_p.resolve().relative_to(sources_root.resolve())
                                    if old_p.is_file():
                                        old_p.unlink(missing_ok=True)
                            except (ValueError, OSError):
                                pass
                    items_map[orig_nid] = {
                        "rel_path": rel_path,
                        "hash": hashlib.sha256(dest_file.read_bytes()).hexdigest(),
                        "updated_at": updated_at,
                        "kind": "file",
                        "status": "synced",
                    }
                    synced_count += 1
                except Exception as exc:
                    rel_stub = f"{rel_dir}/{safe_base}.md" if rel_dir else f"{safe_base}.md"
                    reason = f"下载附件失败: {apply_secret_scrub(str(exc))}"
                    digest = _write_stub_markdown(
                        sources_root / rel_stub,
                        title=title,
                        node_id=orig_nid,
                        doc_type=use_ext.lstrip("."),
                        url=t_url,
                        reason=reason,
                        profile=profile,
                    )
                    items_map[orig_nid] = {
                        "rel_path": rel_stub,
                        "hash": digest,
                        "updated_at": updated_at,
                        "kind": "stub",
                        "status": "stub",
                        "reason": reason,
                        "retryable": True,
                    }
                    stub_items.append({"node_id": orig_nid, "title": title, "reason": reason})
                    download_errors.append({"node_id": orig_nid, "error": apply_secret_scrub(str(exc))})
                finally:
                    if stage_dir is not None:
                        shutil.rmtree(stage_dir, ignore_errors=True)
            else:
                rel_path = f"{rel_dir}/{safe_base}.md" if rel_dir else f"{safe_base}.md"
                reason = f"暂不支持的文件扩展名 ({t_ext or 'unknown'})"
                digest = _write_stub_markdown(
                    sources_root / rel_path,
                    title=title,
                    node_id=orig_nid,
                    doc_type=t_ext or "unknown",
                    url=t_url,
                    reason=reason,
                    profile=profile,
                )
                items_map[orig_nid] = {
                    "rel_path": rel_path,
                    "hash": digest,
                    "updated_at": updated_at,
                    "kind": "stub",
                    "status": "stub",
                    "reason": reason,
                    "retryable": False,
                }
                stub_items.append({"node_id": orig_nid, "title": title, "reason": reason})

        processed += 1
        if processed % CHECKPOINT_EVERY == 0:
            state["checkpoint"] = {"processed": processed, "total": len(discovered_files), "updated_at": iso_shanghai()}
            state["stub_items"] = stub_items
            _save_state(state_path, state)
            _emit(
                {
                    "phase": "fetching",
                    "done": processed,
                    "processed": processed,
                    "total": len(discovered_files),
                    "synced": synced_count,
                    "current": title,
                }
            )

    _emit(
        {
            "phase": "fetching",
            "done": len(discovered_files),
            "total": len(discovered_files),
            "synced": synced_count,
            "current": "",
        }
    )

    deleted_count = 0
    if not _check_redaction_epoch(vdir, expected_redaction_epoch):
        return _aborted_epoch_report("dingtalk_wiki", workspace_id, expected_epoch=int(expected_redaction_epoch or 0))
    if traversal_complete and not traversal_errors:
        deleted_count = _prune_deleted_mirrors(sources_root, items_map, seen_ids)

    now_iso = iso_shanghai()
    state["stub_items"] = stub_items
    state["pending_tasks"] = []
    state["last_sync_at"] = now_iso
    if traversal_complete and not traversal_errors:
        state["last_complete_sync_at"] = now_iso
    state["checkpoint"] = {}
    _save_state(state_path, state)

    index_report = None
    if not skip_vault_index:
        index_report = sync_vault(vdir, config_dir=config_dir, on_progress=on_progress)

    all_errors = traversal_errors + download_errors
    if (discovered_files or traversal_errors) and synced_count == 0 and skipped_count == 0 and all_errors:
        status = "PARTIAL_STALE" if had_prior_synced else "FAILED"
    elif traversal_complete and not traversal_errors and not download_errors and not stub_items:
        status = "SUCCEEDED"
    elif not traversal_complete or traversal_errors:
        status = "PARTIAL_STALE"
    else:
        status = "PARTIAL_SAVED"
    return {
        "ok": status == "SUCCEEDED",
        "status": status,
        "source_type": "dingtalk_wiki",
        "workspace_id": workspace_id,
        "workspace_name": workspace_name,
        "synced_count": synced_count,
        "skipped_count": skipped_count,
        "deleted_count": deleted_count,
        "stub_count": len(stub_items),
        "pending_count": 0,
        "traversal_complete": traversal_complete,
        "errors": all_errors,
        "synced_at": now_iso,
        "index_report": index_report,
    }


def _parse_minutes_datetime(raw: Any) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= 0:
            return None
        if val >= 1e12:
            val /= 1000.0
        try:
            return datetime.fromtimestamp(val, tz=SHANGHAI_TZ)
        except (OSError, OverflowError, ValueError):
            return None
    s = str(raw).strip()
    if not s:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        try:
            val = float(s)
            if val >= 1e12:
                val /= 1000.0
            if val > 0:
                return datetime.fromtimestamp(val, tz=SHANGHAI_TZ)
        except (OSError, OverflowError, ValueError):
            return None
    parsed = parse_iso_shanghai(s)
    if parsed is not None:
        return parsed
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=SHANGHAI_TZ)
        except ValueError:
            continue
    return None


def _render_minutes_basic(raw_basic: str) -> str:
    txt = (raw_basic or "").strip()
    if not txt:
        return ""
    try:
        parsed = json.loads(txt)
    except ValueError:
        return txt
    if isinstance(parsed, dict):
        lines: list[str] = []
        for k, v in parsed.items():
            if v is None or v == "":
                continue
            if isinstance(v, list):
                vs = "、".join(str(x) for x in v if x is not None and str(x).strip())
            elif isinstance(v, dict):
                vs = json.dumps(v, ensure_ascii=False)
            else:
                vs = str(v)
            if vs.strip():
                lines.append(f"- **{k}**：{vs.strip()}")
        return "\n".join(lines) if lines else txt
    return txt


def _render_minutes_todos_table(raw_todos: str) -> str:
    txt = (raw_todos or "").strip()
    if not txt:
        return ""
    rows: list[list[str]] = []
    # Attempt JSON list / envelope first
    try:
        parsed = json.loads(txt)
    except ValueError:
        parsed = None
    todo_items: list[Any] = []
    if isinstance(parsed, list):
        todo_items = parsed
    elif isinstance(parsed, dict):
        for k in ("todos", "actionItems", "action_items", "items", "list", "data"):
            cand = parsed.get(k)
            if isinstance(cand, list):
                todo_items = cand
                break
    if todo_items:
        for idx, item in enumerate(todo_items, start=1):
            if isinstance(item, dict):
                action = str(
                    item.get("content") or item.get("title") or item.get("action") or item.get("text") or item.get("todo") or ""
                ).strip()
                owner = str(
                    item.get("owner") or item.get("assignee") or item.get("executor") or item.get("responsible") or ""
                ).strip()
                if isinstance(item.get("owners"), list):
                    owner = owner or "、".join(str(x) for x in item["owners"] if x)
                due = str(
                    item.get("deadline") or item.get("dueDate") or item.get("due") or item.get("endTime") or ""
                ).strip()
                status_val = str(item.get("status") or item.get("state") or ("已完成" if item.get("done") else "")).strip()
                if action:
                    rows.append([str(idx), _escape_md_cell(action), _escape_md_cell(owner or "-"), _escape_md_cell(due or "-"), _escape_md_cell(status_val or "待办")])
            elif isinstance(item, str) and item.strip():
                rows.append([str(idx), _escape_md_cell(item.strip()), "-", "-", "待办"])
    else:
        # Attempt structured Markdown / bullet lines
        item_re = re.compile(r"^\s*(?:[-*•]|\d+[.)、])\s*(?:\[([ xX])\]\s*)?(.+?)\s*$")
        for line in txt.splitlines():
            m = item_re.match(line)
            if not m:
                continue
            done_mark, content = m.group(1), m.group(2).strip()
            if not content:
                continue
            owner = "-"
            due = "-"
            status_val = "已完成" if (done_mark and done_mark.lower() == "x") else "待办"
            m_owner = re.search(r"(?:负责人|指派给|owner)\s*[:：]\s*([^|｜;；,，\s]+)", content, re.I)
            if m_owner:
                owner = m_owner.group(1).strip()
            m_due = re.search(r"(?:截止|deadline|due)\s*[:：]\s*([^|｜;；,，]+)", content, re.I)
            if m_due:
                due = m_due.group(1).strip()
            if "|" in content and not owner != "-":
                parts = [p.strip() for p in content.split("|") if p.strip()]
                if len(parts) >= 2:
                    content = parts[0]
                    owner = parts[1]
                if len(parts) >= 3:
                    due = parts[2]
                if len(parts) >= 4:
                    status_val = parts[3]
            rows.append(
                [
                    str(len(rows) + 1),
                    _escape_md_cell(content),
                    _escape_md_cell(owner),
                    _escape_md_cell(due),
                    _escape_md_cell(status_val),
                ]
            )

    if not rows:
        return txt
    header = [["序号", "行动项", "负责人", "截止时间", "状态"]]
    return _render_gfm_table(header + rows)


_TRANSCRIPT_TS_RE = re.compile(r"(?:\[(\d{1,2}:\d{2}(?::\d{2})?)\]|^(\d{1,2}:\d{2}(?::\d{2})?)\b)")
_TRANSCRIPT_SPEAKER_RE = re.compile(r"^(?:\[\d{1,2}:\d{2}(?::\d{2})?\]\s*)?([^\s:：]{1,16})\s*[:：]")


def _norm_hm(raw_ts: str) -> str:
    parts = (raw_ts or "").strip().split(":")
    if len(parts) == 3:
        return f"{int(parts[0]):02d}:{int(parts[1]):02d}"
    if len(parts) == 2:
        return f"{int(parts[0]):02d}:{int(parts[1]):02d}"
    return raw_ts


def _chunk_transcript(raw_transcript: str, *, target_lines: int = 100, max_lines: int = 120) -> list[tuple[str, str]]:
    """Split transcript into H3 sub-chunks of ~80-120 lines (strictly <= 130 incl. heading)."""
    lines = raw_transcript.splitlines()
    if not lines:
        return []
    chunks: list[list[str]] = []
    cur: list[str] = []
    for ln in lines:
        cur.append(ln)
        if len(cur) >= max_lines:
            chunks.append(cur)
            cur = []
        elif len(cur) >= target_lines and (not ln.strip() or _TRANSCRIPT_SPEAKER_RE.match(ln.strip())):
            chunks.append(cur)
            cur = []
    if cur:
        # Avoid tiny trailing orphan chunk by merging only when total stays <= max_lines
        if chunks and len(cur) < 15 and len(chunks[-1]) + len(cur) <= max_lines:
            chunks[-1].extend(cur)
        else:
            chunks.append(cur)

    result: list[tuple[str, str]] = []
    for idx, ch_lines in enumerate(chunks, start=1):
        start_hm = ""
        end_hm = ""
        speakers: list[str] = []
        seen_spk: set[str] = set()
        for ln in ch_lines:
            s = ln.strip()
            if not s:
                continue
            tm = _TRANSCRIPT_TS_RE.search(s)
            if tm:
                hm = _norm_hm(tm.group(1) or tm.group(2))
                if not start_hm:
                    start_hm = hm
                end_hm = hm
            sm = _TRANSCRIPT_SPEAKER_RE.match(s)
            if sm:
                spk = sm.group(1).strip()
                if spk and not re.fullmatch(r"\d{1,2}", spk) and spk not in seen_spk:
                    seen_spk.add(spk)
                    speakers.append(spk)
        range_label = f"{start_hm}–{end_hm}" if start_hm else f"00:00–00:00 第{idx}段"
        spk_label = "、".join(speakers[:3])
        if len(speakers) > 3:
            spk_label += f" 等{len(speakers)}人"
        heading = f"### {range_label} {spk_label}".strip() if spk_label else f"### {range_label}"
        result.append((heading, "\n".join(ch_lines).strip()))
    return result


def _assemble_minutes_markdown(
    *,
    task_uuid: str,
    title: str,
    profile: str,
    recorded_at: str,
    pack_files: list[Path],
    redaction_count: int = 0,
    source_mtime: str = "",
    source_author: str = "",
    vault_name: str = "",
    sensitive: bool = False,
) -> str:
    sections: dict[str, str] = {}
    for fp in pack_files:
        if fp.suffix.lower() not in {".md", ".txt", ".json"}:
            continue
        stem = fp.stem.lower()
        try:
            raw = fp.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not raw:
            continue
        if "summary" in stem:
            sections["summary"] = raw
        elif "transcript" in stem:
            sections["transcript"] = raw
        elif "keyword" in stem:
            sections["keywords"] = raw
        elif "todo" in stem or "action" in stem:
            sections["todos"] = raw
        elif "basic" in stem:
            sections["basic"] = raw

    total_redactions = int(redaction_count)
    clean_title = apply_secret_scrub(title)
    clean_author = apply_secret_scrub(source_author or "")
    clean_sections: dict[str, str] = {}
    for k, v in sections.items():
        clean_sections[k] = apply_secret_scrub(v)

    if sensitive:
        clean_title, n_t = redact_sensitive_text(clean_title)
        total_redactions += n_t
        clean_author, n_a = redact_sensitive_text(clean_author)
        total_redactions += n_a
        for k, v in list(clean_sections.items()):
            red_v, n_v = redact_sensitive_text(v)
            clean_sections[k] = red_v
            total_redactions += n_v

    dt_start = _parse_minutes_datetime(recorded_at) or _parse_minutes_datetime(source_mtime)
    date_str = dt_start.strftime("%Y-%m-%d") if dt_start is not None else today_shanghai()
    dt_mtime = _parse_minutes_datetime(source_mtime) or dt_start
    eff_mtime = iso_shanghai(dt_mtime) if dt_mtime is not None else iso_shanghai()

    # Infer author from basic section if not passed explicitly
    if not clean_author and clean_sections.get("basic"):
        try:
            bobj = json.loads(clean_sections["basic"])
            if isinstance(bobj, dict):
                for ak in ("hostName", "host", "creatorName", "creator", "ownerName", "organizer", "author"):
                    av = str(bobj.get(ak) or "").strip()
                    if av:
                        clean_author = av
                        break
        except ValueError:
            pass
    eff_author = _sanitize_meta_value(clean_author, max_len=12, fallback="未知")
    space_label = _sanitize_meta_value(vault_name or "听记", max_len=10, fallback="听记")
    uuid10 = re.sub(r"[^A-Za-z0-9_-]", "", str(task_uuid or ""))[:10] or str(task_uuid or "")[:10]
    h1_title = _sanitize_meta_value(clean_title, max_len=60, fallback="会议")

    # 5-key / 7-line non-colliding inner YAML + blank + H1 + blank + 4-line hard-quota header = 14 lines (<= 15)
    parts = [
        "---",
        "source_type: dingtalk_minutes",
        f"source_mtime: {json.dumps(eff_mtime, ensure_ascii=False)}",
        f"source_author: {json.dumps(eff_author, ensure_ascii=False)}",
        f"task_uuid: {json.dumps(str(task_uuid or ''), ensure_ascii=False)}",
        f"redaction_count: {total_redactions}",
        "---",
        "",
        f"# {date_str} {h1_title} 会议纪要",
        "",
        f"- 来源: 钉钉AI听记·{space_label}",
        f"- 日期: {date_str}",
        f"- 作者: {eff_author}",
        f"- 编号: {uuid10}",
        "",
        "> 说明：仅归档文本产物（摘要内嵌图片未离线保存）。",
    ]
    if clean_sections.get("basic"):
        parts.extend(["", "## 会议基本信息", "", _render_minutes_basic(clean_sections["basic"])])
    if clean_sections.get("keywords"):
        parts.extend(["", "## 关键词", "", clean_sections["keywords"]])
    if clean_sections.get("summary"):
        parts.extend(["", "## 会议摘要", "", clean_sections["summary"]])
    if clean_sections.get("todos"):
        parts.extend(["", "## 行动项", "", _render_minutes_todos_table(clean_sections["todos"])])
    if clean_sections.get("transcript"):
        chunks = _chunk_transcript(clean_sections["transcript"])
        parts.extend(["", "## 完整逐字稿"])
        for heading, chunk_body in chunks:
            parts.extend(["", heading, "", chunk_body])
    return "\n".join(parts).rstrip() + "\n"


def sync_dingtalk_minutes_to_vault(
    runner: DwsReadOnlyRunner,
    *,
    profile: str,
    scope: str = "all",
    days: int = 90,
    tag_id: str = "",
    vault_name: str = "",
    vault_dir: Path,
    config_dir: Path | None = None,
    force: bool = False,
    sensitive: bool = False,
    expected_redaction_epoch: int | None = None,
    request_interval: float = DEFAULT_REQUEST_INTERVAL,
    sleep_fn: Callable[[float], None] = time.sleep,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    skip_vault_index: bool = False,
) -> dict[str, Any]:
    """Incrementally mirror DingTalk AI Minutes text packs into a local read-only vault."""
    _auth_precheck(runner, profile)

    vdir = Path(vault_dir).expanduser().resolve()
    if not _check_redaction_epoch(vdir, expected_redaction_epoch):
        target_key = f"{scope}:{tag_id or f'days-{days}'}"
        return _aborted_epoch_report("dingtalk_minutes", target_key, expected_epoch=int(expected_redaction_epoch or 0))
    cfg = VaultConfig.load(vdir)
    sources_root = cfg.sources_root
    sources_root.mkdir(parents=True, exist_ok=True)
    target_id = f"{scope}:{tag_id or f'days-{days}'}"
    state_path = vdir / SYNC_STATE_FILENAME
    state = _load_state(
        state_path,
        profile=profile,
        source_type="dingtalk_minutes",
        target_id=target_id,
    )
    items_map: dict[str, Any] = state["items"]
    had_prior_synced = any(
        isinstance(v, dict) and v.get("status") == "synced" and v.get("rel_path")
        for v in items_map.values()
    )
    pending_tasks: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    eff_scope = scope if scope in {"mine", "shared", "all"} else "all"
    if tag_id:
        list_sub = "tag"
        list_args = ["query", "--tag-id", tag_id]
    elif days and int(days) > 0:
        start_dt = (datetime.now(timezone.utc) - timedelta(days=int(days))).astimezone(timezone(timedelta(hours=8)))
        list_sub = "+search"
        list_args = ["--scope", eff_scope, "--start", start_dt.replace(microsecond=0).isoformat(), "--page-all"]
    else:
        list_sub = f"+list-{eff_scope}"
        list_args = ["--page-all"]

    def _emit(payload: dict[str, Any]) -> None:
        if on_progress is None:
            return
        try:
            on_progress(payload)
        except Exception:
            pass

    listing_complete = False
    minutes_list: list[dict[str, Any]] = []
    _emit({"phase": "listing", "done": 0, "total": 0, "current": vault_name or "钉钉 AI 听记"})
    try:
        payload = _call_with_retry(
            runner,
            "minutes",
            list_sub,
            list_args,
            profile=profile,
            request_interval=request_interval,
            sleep_fn=sleep_fn,
        )
        minutes_list, listing_complete = _extract_list_and_completeness(payload, ("items", "minutes", "list", "tasks"))
    except Exception as exc:
        errors.append({"task_uuid": target_id, "error": apply_secret_scrub(str(exc))})
        listing_complete = False

    seen_ids: set[str] = set()
    synced_count = 0
    skipped_count = 0
    processed = 0
    sources_resolved = sources_root.resolve()

    for idx, item in enumerate(minutes_list, start=1):
        if not _check_redaction_epoch(vdir, expected_redaction_epoch):
            return _aborted_epoch_report("dingtalk_minutes", target_id, expected_epoch=int(expected_redaction_epoch or 0))
        task_uuid = str(item.get("taskUuid") or item.get("task_uuid") or item.get("id") or "").strip()
        if not task_uuid:
            continue
        seen_ids.add(task_uuid)
        title = str(item.get("title") or item.get("name") or f"听记-{task_uuid[:8]}").strip()
        _emit(
            {
                "phase": "fetching",
                "done": idx - 1,
                "total": len(minutes_list),
                "synced": synced_count,
                "current": title,
            }
        )
        start_raw = str(
            item.get("startTime") or item.get("recordedAt") or item.get("createTime") or item.get("updatedAt") or ""
        ).strip()
        updated_raw = str(
            item.get("updatedAt")
            or item.get("modifiedAt")
            or item.get("updateTime")
            or item.get("modifiedTime")
            or item.get("gmtModified")
            or ""
        ).strip()
        version_key = updated_raw or start_raw
        author_raw = str(
            item.get("hostName")
            or item.get("creatorName")
            or item.get("ownerName")
            or item.get("author")
            or item.get("creator")
            or ""
        ).strip()
        run_status = str(item.get("status") or item.get("state") or "").strip().lower()
        if run_status in {"transcribing", "processing", "running", "pending", "analyzing", "recording"}:
            pending_tasks.append({"task_uuid": task_uuid, "title": title, "status": run_status})
            continue

        dt_start = _parse_minutes_datetime(start_raw) or _parse_minutes_datetime(updated_raw)
        date_str = dt_start.strftime("%Y-%m-%d") if dt_start is not None else today_shanghai()
        ym = date_str[:7]
        title_slug = _sanitize_segment(title, fallback=task_uuid[:8], max_len=48)
        uuid8 = re.sub(r"[^A-Za-z0-9_-]", "", task_uuid)[:8] or task_uuid[:8]
        rel_path = f"minutes/{ym}/{date_str}_{title_slug}__{uuid8}.md"

        prev = items_map.get(task_uuid) if isinstance(items_map.get(task_uuid), dict) else None
        rel_prev = str(prev.get("rel_path") or "").strip() if prev else ""
        if (
            not force
            and prev
            and prev.get("updated_at") == version_key
            and version_key
            and rel_prev == rel_path
            and (sources_root / rel_prev).is_file()
        ):
            skipped_count += 1
            continue

        stage_dir: Path | None = None
        try:
            pack_res, stage_dir, files = _call_stage_with_retry(
                runner,
                "minutes",
                "+export-pack",
                lambda rel, _tid=task_uuid: [
                    "--id",
                    _tid,
                    "--artifacts",
                    "basic,summary,keywords,transcript,todos",
                    "--output",
                    rel,
                ],
                rel_output="./pack",
                profile=profile,
                timeout_sec=180,
                request_interval=request_interval,
                sleep_fn=sleep_fn,
            )
            redaction_count = 0
            if isinstance(pack_res, dict):
                redaction_count = int(pack_res.get("redactionCount") or pack_res.get("redaction_count") or 0)
            md_text = _assemble_minutes_markdown(
                task_uuid=task_uuid,
                title=title,
                profile=profile,
                recorded_at=start_raw or updated_raw,
                pack_files=files,
                redaction_count=redaction_count,
                source_mtime=updated_raw or start_raw,
                source_author=author_raw,
                vault_name=vault_name,
                sensitive=sensitive,
            )
            if not _check_redaction_epoch(vdir, expected_redaction_epoch):
                return _aborted_epoch_report(
                    "dingtalk_minutes", target_id, expected_epoch=int(expected_redaction_epoch or 0)
                )
            dest = sources_root / rel_path
            atomic_write_text(dest, md_text)
            items_map[task_uuid] = {
                "rel_path": rel_path,
                "hash": _sha256_text(md_text),
                "updated_at": version_key,
                "recorded_at": start_raw,
                "kind": "minutes",
                "status": "synced",
            }
            # Symlink-safe migration cleanup of legacy flat `<title>__<uuid10>.md` (or previous path)
            if rel_prev and rel_prev != rel_path:
                old_raw = sources_root / rel_prev
                try:
                    if not old_raw.is_symlink():
                        old_resolved = old_raw.resolve()
                        old_resolved.relative_to(sources_resolved)
                        if old_resolved.is_file():
                            old_resolved.unlink(missing_ok=True)
                except (ValueError, OSError):
                    pass
            synced_count += 1
        except DwsError as exc:
            msg_low = str(exc).lower()
            if exc.reason == "dws_busy":
                errors.append({"task_uuid": task_uuid, "error": apply_secret_scrub(str(exc))})
            elif "transcri" in msg_low or "pending" in msg_low or "empty" in msg_low:
                pending_tasks.append({"task_uuid": task_uuid, "title": title, "status": "pending_transcript"})
            else:
                errors.append({"task_uuid": task_uuid, "error": apply_secret_scrub(str(exc))})
        finally:
            if stage_dir is not None:
                shutil.rmtree(stage_dir, ignore_errors=True)

        processed += 1
        if processed % CHECKPOINT_EVERY == 0:
            state["checkpoint"] = {"processed": processed, "total": len(minutes_list), "updated_at": iso_shanghai()}
            state["pending_tasks"] = pending_tasks
            _save_state(state_path, state)
            _emit(
                {
                    "phase": "fetching",
                    "done": processed,
                    "processed": processed,
                    "total": len(minutes_list),
                    "synced": synced_count,
                    "current": title,
                }
            )

    _emit(
        {
            "phase": "fetching",
            "done": len(minutes_list),
            "total": len(minutes_list),
            "synced": synced_count,
            "current": "",
        }
    )

    if not _check_redaction_epoch(vdir, expected_redaction_epoch):
        return _aborted_epoch_report("dingtalk_minutes", target_id, expected_epoch=int(expected_redaction_epoch or 0))

    deleted_count = 0
    can_prune = listing_complete and not errors and (not tag_id) and (not days or int(days) <= 0)
    if can_prune:
        deleted_count = _prune_deleted_mirrors(sources_root, items_map, seen_ids)

    now_iso = iso_shanghai()
    state["pending_tasks"] = pending_tasks
    state["stub_items"] = []
    state["last_sync_at"] = now_iso
    if listing_complete and not errors:
        state["last_complete_sync_at"] = now_iso
    state["checkpoint"] = {}
    _save_state(state_path, state)

    index_report = None
    if not skip_vault_index:
        index_report = sync_vault(vdir, config_dir=config_dir, on_progress=on_progress)

    if minutes_list and synced_count == 0 and skipped_count == 0 and errors:
        status = "PARTIAL_STALE" if had_prior_synced else "FAILED"
    elif not listing_complete and synced_count == 0 and skipped_count == 0 and errors:
        status = "PARTIAL_STALE" if had_prior_synced else "FAILED"
    elif listing_complete and not errors and not pending_tasks:
        status = "SUCCEEDED"
    elif not listing_complete:
        status = "PARTIAL_STALE"
    else:
        status = "PARTIAL_SAVED"
    return {
        "ok": status == "SUCCEEDED",
        "status": status,
        "source_type": "dingtalk_minutes",
        "target_id": target_id,
        "vault_name": vault_name,
        "synced_count": synced_count,
        "skipped_count": skipped_count,
        "deleted_count": deleted_count,
        "stub_count": 0,
        "pending_count": len(pending_tasks),
        "listing_complete": listing_complete,
        "errors": errors,
        "synced_at": now_iso,
        "index_report": index_report,
    }
