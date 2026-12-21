"""Local-only read-only DingTalk MCP server (`wctx dingtalk serve`).

Exposes a compact 2-tool stdio JSON-RPC surface (`dingtalk_search`, `dingtalk_read`)
backed exclusively by `DwsReadOnlyRunner` with `DWS_ALLOW_SEND=0` enforced.
Never mounted on the HTTP Gateway and strictly opt-in (default OFF) across AI clients.
"""

from __future__ import annotations

import inspect
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

from . import __version__
from .dws_client import (
    DwsBinaryManager,
    DwsError,
    DwsReadOnlyRunner,
    DwsWriteBlockedError,
    _parse_profiles_payload,
)

SERVER_NAME = "wiki-dingtalk"
MAX_STDIN_BYTES = 4 * 1024 * 1024
SUPPORTED_PROTOCOL_VERSIONS = (
    "2026-07-28",
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
DEFAULT_MINUTES_ARTIFACTS = "basic,summary,keywords,todos,transcript"
_ALLOWED_MINUTES_ARTIFACTS = ("basic", "summary", "keywords", "todos", "transcript")
_SEARCH_SCOPES = ("all", "groups", "dms", "at_me", "unread", "docs", "minutes")
_READ_TARGET_TYPES = ("conversation", "conversation_info", "doc", "minutes")

_GROUP_TYPE_TOKENS = frozenset(
    {"group", "groupchat", "group_chat", "normal_group", "internal_group", "2"}
)
_DM_TYPE_TOKENS = frozenset(
    {"dm", "direct", "single", "singlechat", "single_chat", "p2p", "one_to_one", "private", "1"}
)
_CONV_TYPE_KEYS = (
    "conversationType",
    "conversation_type",
    "chatType",
    "chat_type",
    "convType",
    "sessionType",
    "groupType",
    "type",
)
_SINGLE_CHAT_KEYS = ("singleChat", "single_chat", "isSingleChat")
_CURSOR_KEYS = (
    "nextCursor",
    "next_cursor",
    "nextPageToken",
    "next_page_token",
    "nextToken",
    "next_token",
    "cursor",
)

_READ_ONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}

DINGTALK_TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "dingtalk_search",
        "description": "Read-only DingTalk search across groups, DMs, @me, unread, docs, and AI minutes.",
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "enum": list(_SEARCH_SCOPES),
                    "default": "all",
                },
                "query": {"type": "string"},
                "conversation_id": {"type": "string"},
                "sender": {"type": "string"},
                "days": {"type": "integer", "minimum": 1, "maximum": 30, "default": 7},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                "cursor": {"type": "string"},
            },
        },
    },
    {
        "name": "dingtalk_read",
        "description": "Read a DingTalk conversation, info, doc, or AI minutes (+transcript fallback if missing).",
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_type": {
                    "type": "string",
                    "enum": list(_READ_TARGET_TYPES),
                },
                "id": {"type": "string"},
                "keyword": {"type": "string"},
                "start": {"type": "string", "description": "ISO-8601"},
                "end": {"type": "string", "description": "ISO-8601"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 30},
                "cursor": {"type": "string"},
                "artifacts": {
                    "type": "string",
                    "default": DEFAULT_MINUTES_ARTIFACTS,
                },
            },
            "required": ["target_type", "id"],
        },
    },
]

_SERVER_INSTRUCTIONS = (
    "Local read-only DingTalk MCP (DWS_ALLOW_SEND=0). "
    "Supports searching groups, DMs, @me, unread chats, docs, and AI minutes, "
    "and reading conversations, conversation metadata, docs, and minutes transcripts. "
    "No write or send operations exist."
)


def _clamp_int(val: Any, *, default: int, minimum: int, maximum: int) -> int:
    if val is None or val == "":
        return default
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        raise ValueError(f"Expected integer, got {val!r}")
    return max(minimum, min(maximum, parsed))


def _make_binary_manager(
    config_dir: Path | str,
    *,
    dws_home: Path | str | None = None,
) -> DwsBinaryManager:
    cfg_dir = Path(config_dir).expanduser().resolve()
    resolved_dws_home = (
        Path(dws_home).expanduser().resolve()
        if dws_home is not None and str(dws_home).strip()
        else None
    )
    params = inspect.signature(DwsBinaryManager.__init__).parameters
    if "dws_home" in params:
        return DwsBinaryManager(cfg_dir, dws_home=resolved_dws_home)
    mgr = DwsBinaryManager(cfg_dir)
    if resolved_dws_home is not None:
        mgr.dws_home = resolved_dws_home
    return mgr


def _read_console_active_profile(config_dir: Path | str) -> str:
    console_path = Path(config_dir).expanduser().resolve() / "console.json"
    if not console_path.is_file():
        return ""
    try:
        data = json.loads(console_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    dt = data.get("dingtalk")
    if not isinstance(dt, dict):
        return ""
    return str(dt.get("active_profile") or "").strip()


def _resolve_active_profile(
    runner: Any,
    config_dir: Path | str,
    explicit_profile: str = "",
) -> str:
    prof = str(explicit_profile or "").strip()
    if prof:
        return prof
    prof = _read_console_active_profile(config_dir)
    if prof:
        return prof
    payload = runner.run_json("profile", "list", [], timeout_sec=15)
    profiles = _parse_profiles_payload(payload)
    if not profiles:
        raise DwsError("尚未登录或选定钉钉组织账号", category="auth", reason="auth_required")
    if len(profiles) == 1:
        return str(profiles[0]["profile"])
    org_currents = [p for p in profiles if p.get("is_org_current")]
    if len(org_currents) == 1:
        return str(org_currents[0]["profile"])
    raise DwsError(
        "检测到多个钉钉组织账号且未指定 active_profile，请先选定默认组织账号",
        category="auth",
        reason="profile_ambiguous",
    )


def _extract_holders(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    holders: list[dict[str, Any]] = [payload]
    for container_key in ("data", "result"):
        sub = payload.get(container_key)
        if isinstance(sub, dict):
            holders.append(sub)
    return holders


def _extract_items_and_cursor(
    payload: Any,
    list_keys: tuple[str, ...],
) -> tuple[list[dict[str, Any]], str, bool]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)], "", False
    if not isinstance(payload, dict):
        return [], "", False

    holders = _extract_holders(payload)
    items: list[dict[str, Any]] = []
    found = False
    for holder in holders:
        for key in list_keys:
            cand = holder.get(key)
            if isinstance(cand, list):
                items = [x for x in cand if isinstance(x, dict)]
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

    meta_objs: list[dict[str, Any]] = []
    for holder in holders:
        meta = holder.get("meta")
        if isinstance(meta, dict):
            meta_objs.append(meta)
            pag = meta.get("pagination")
            if isinstance(pag, dict):
                meta_objs.append(pag)

    scan_objs = [*holders, *meta_objs]
    next_cursor = ""
    for obj in scan_objs:
        for ckey in _CURSOR_KEYS:
            cval = obj.get(ckey)
            if cval is not None and not isinstance(cval, bool):
                sval = str(cval).strip()
                if sval and sval != "0":
                    next_cursor = sval
                    break
        if next_cursor:
            break

    has_more = bool(next_cursor)
    for obj in scan_objs:
        if obj.get("hasMore") is True or obj.get("has_more") is True:
            has_more = True
        if obj.get("truncated") is True:
            has_more = True
        if "autoPageComplete" in obj and obj["autoPageComplete"] is False:
            has_more = True
        if "complete" in obj and obj["complete"] is False:
            has_more = True
    return items, next_cursor, has_more


def _classify_conversation_type(row: dict[str, Any]) -> str:
    candidates: list[dict[str, Any]] = [row]
    conv = row.get("conversation")
    if isinstance(conv, dict):
        candidates.append(conv)
    for obj in candidates:
        for skey in _SINGLE_CHAT_KEYS:
            if skey in obj and isinstance(obj[skey], bool):
                return "dm" if obj[skey] else "group"
        for key in _CONV_TYPE_KEYS:
            raw = obj.get(key)
            if raw is None or raw == "":
                continue
            norm = str(raw).strip().lower()
            if norm in _GROUP_TYPE_TOKENS or norm.endswith("_group"):
                return "group"
            if norm in _DM_TYPE_TOKENS:
                return "dm"
    return ""


def _filter_by_conversation_type(
    rows: list[dict[str, Any]],
    want_kind: str,
    limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    if not rows:
        return [], False
    classified = [_classify_conversation_type(row) for row in rows]
    if all(kind == "" for kind in classified):
        return rows[:limit], True
    filtered = [row for row, kind in zip(rows, classified) if kind == want_kind]
    return filtered[:limit], False


def _normalize_artifacts(raw: Any) -> tuple[str, list[str]]:
    text = str(raw if raw is not None else DEFAULT_MINUTES_ARTIFACTS).strip()
    if not text:
        text = DEFAULT_MINUTES_ARTIFACTS
    selected: list[str] = []
    for part in text.split(","):
        tok = part.strip().lower()
        if tok in _ALLOWED_MINUTES_ARTIFACTS and tok not in selected:
            selected.append(tok)
    if not selected:
        selected = list(_ALLOWED_MINUTES_ARTIFACTS)
    return ",".join(selected), selected


def _has_non_empty_transcript(payload: Any) -> bool:
    if isinstance(payload, str):
        return bool(payload.strip())
    if not isinstance(payload, dict):
        return False
    objs = _extract_holders(payload)
    extra_objs: list[dict[str, Any]] = []
    for obj in objs:
        art = obj.get("artifacts")
        if isinstance(art, dict):
            extra_objs.append(art)
    for obj in [*objs, *extra_objs]:
        for key in ("transcript", "transcriptText", "transcript_text", "segments", "utterances", "paragraphs"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return True
            if isinstance(val, list) and len(val) > 0:
                return True
            if isinstance(val, dict) and len(val) > 0:
                return True
    return False


def _filter_messages_by_keyword(rows: list[dict[str, Any]], keyword: str) -> list[dict[str, Any]]:
    needle = keyword.strip().lower()
    if not needle:
        return rows
    matched: list[dict[str, Any]] = []
    for row in rows:
        blob = json.dumps(row, ensure_ascii=False).lower()
        if needle in blob:
            matched.append(row)
    return matched


def _dispatch_search(
    runner: Any,
    args: dict[str, Any],
    *,
    profile: str,
) -> dict[str, Any]:
    scope = str(args.get("scope") or "all").strip().lower()
    if scope not in _SEARCH_SCOPES:
        raise ValueError(f"Unsupported scope: {scope!r}; expected one of {_SEARCH_SCOPES}")
    query = str(args.get("query") or "").strip()
    conversation_id = str(args.get("conversation_id") or "").strip()
    sender = str(args.get("sender") or "").strip()
    days = _clamp_int(args.get("days"), default=7, minimum=1, maximum=30)
    limit = _clamp_int(args.get("limit"), default=20, minimum=1, maximum=50)
    cursor = str(args.get("cursor") or "").strip()

    if scope == "groups":
        fetch_limit = min(limit * 3, 100)
        if query or conversation_id or sender:
            q_args = ["--days", str(days), "--limit", str(fetch_limit)]
            if query:
                q_args.extend(["--query", query])
            if conversation_id:
                q_args.extend(["--group", conversation_id])
            if sender:
                q_args.extend(["--sender", sender])
            if cursor:
                q_args.extend(["--cursor", cursor])
            raw = runner.run_json("chat", "+search-msg", q_args, profile=profile)
            rows, next_cursor, has_more = _extract_items_and_cursor(
                raw, ("messages", "items", "results", "list")
            )
            filtered, fallback = _filter_by_conversation_type(rows, "group", limit)
        else:
            g_args = ["--limit", str(fetch_limit)]
            if cursor:
                g_args.extend(["--cursor", cursor])
            raw = runner.run_json("chat", "+my-groups", g_args, profile=profile)
            rows, next_cursor, has_more = _extract_items_and_cursor(
                raw, ("groups", "chats", "conversations", "items", "list")
            )
            if not rows:
                filtered, fallback = [], False
            else:
                classified = [_classify_conversation_type(row) for row in rows]
                if all(kind == "" for kind in classified):
                    filtered, fallback = rows[:limit], True
                else:
                    filtered = [row for row, kind in zip(rows, classified) if kind != "dm"][:limit]
                    fallback = False
        return {
            "scope": scope,
            "items": filtered,
            "count": len(filtered),
            "unfiltered_fallback": fallback,
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    if scope == "dms":
        fetch_limit = min(limit * 3, 100)
        q_args = ["--days", str(days), "--limit", str(fetch_limit)]
        if query:
            q_args.extend(["--query", query])
        if conversation_id:
            q_args.extend(["--group", conversation_id])
        if sender:
            q_args.extend(["--sender", sender])
        if cursor:
            q_args.extend(["--cursor", cursor])
        raw = runner.run_json("chat", "+search-msg", q_args, profile=profile)
        rows, next_cursor, has_more = _extract_items_and_cursor(
            raw, ("messages", "items", "results", "list")
        )
        filtered, fallback = _filter_by_conversation_type(rows, "dm", limit)
        return {
            "scope": scope,
            "items": filtered,
            "count": len(filtered),
            "unfiltered_fallback": fallback,
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    if scope == "at_me":
        a_args = ["--days", str(days), "--limit", str(limit)]
        if cursor:
            a_args.extend(["--cursor", cursor])
        raw = runner.run_json("chat", "+at-me", a_args, profile=profile)
        rows, next_cursor, has_more = _extract_items_and_cursor(
            raw, ("messages", "items", "results", "list")
        )
        return {
            "scope": scope,
            "items": rows[:limit],
            "count": len(rows[:limit]),
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    if scope == "unread":
        u_args = ["--count", str(limit)]
        if cursor:
            u_args.extend(["--cursor", cursor])
        raw = runner.run_json("chat", "+unread-chats", u_args, profile=profile)
        rows, next_cursor, has_more = _extract_items_and_cursor(
            raw, ("chats", "conversations", "groups", "items", "list")
        )
        return {
            "scope": scope,
            "items": rows[:limit],
            "count": len(rows[:limit]),
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    if scope == "docs":
        if not query:
            raise ValueError("scope='docs' requires non-empty query")
        d_args = ["--query", query]
        if cursor:
            d_args.extend(["--cursor", cursor])
        raw = runner.run_json("doc", "+search", d_args, profile=profile)
        rows, next_cursor, has_more = _extract_items_and_cursor(
            raw, ("docs", "nodes", "results", "items", "list")
        )
        return {
            "scope": scope,
            "items": rows[:limit],
            "count": len(rows[:limit]),
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    if scope == "minutes":
        m_args = ["--scope", "all", "--limit", str(limit)]
        if query:
            m_args.extend(["--query", query])
        if cursor:
            m_args.extend(["--cursor", cursor])
        raw = runner.run_json("minutes", "+search", m_args, profile=profile)
        rows, next_cursor, has_more = _extract_items_and_cursor(
            raw, ("minutes", "tasks", "items", "results", "list")
        )
        return {
            "scope": scope,
            "items": rows[:limit],
            "count": len(rows[:limit]),
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    # scope == "all": fan out across chat (+ docs if query) + minutes
    errors: list[dict[str, str]] = []
    merged: list[dict[str, Any]] = []
    sub_calls: list[tuple[str, str, str, list[str], tuple[str, ...]]] = []

    q_args = ["--days", str(days), "--limit", str(limit)]
    if query:
        q_args.extend(["--query", query])
    if conversation_id:
        q_args.extend(["--group", conversation_id])
    if sender:
        q_args.extend(["--sender", sender])
    if cursor:
        q_args.extend(["--cursor", cursor])
    sub_calls.append(("chat", "chat", "+search-msg", q_args, ("messages", "items", "results", "list")))

    if not conversation_id and not sender:
        if query:
            sub_calls.append(("doc", "doc", "+search", ["--query", query], ("docs", "nodes", "results", "items", "list")))
        m_args = ["--scope", "all", "--limit", str(limit)]
        if query:
            m_args.extend(["--query", query])
        sub_calls.append(("minutes", "minutes", "+search", m_args, ("minutes", "tasks", "items", "results", "list")))

    succeeded = 0
    for kind, svc, sub, sub_args, keys in sub_calls:
        try:
            raw = runner.run_json(svc, sub, sub_args, profile=profile)
            rows, _nc, _hm = _extract_items_and_cursor(raw, keys)
            succeeded += 1
            for row in rows[:limit]:
                item = dict(row)
                item.setdefault("_source_kind", kind)
                merged.append(item)
        except DwsError as exc:
            errors.append({"source": kind, "error": str(exc), "category": exc.category, "reason": exc.reason})

    if succeeded == 0 and errors:
        first = errors[0]
        raise DwsError(first["error"], category=first.get("category") or "api", reason=first.get("reason") or "")

    out: dict[str, Any] = {
        "scope": "all",
        "items": merged[:limit],
        "count": len(merged[:limit]),
    }
    if errors:
        out["errors"] = errors
    return out


def _dispatch_read(
    runner: Any,
    args: dict[str, Any],
    *,
    profile: str,
) -> dict[str, Any]:
    target_type = str(args.get("target_type") or "").strip().lower()
    if target_type not in _READ_TARGET_TYPES:
        raise ValueError(f"Unsupported target_type: {target_type!r}; expected one of {_READ_TARGET_TYPES}")
    target_id = str(args.get("id") or "").strip()
    if not target_id:
        raise ValueError("Missing required parameter 'id'")

    keyword = str(args.get("keyword") or "").strip()
    start = str(args.get("start") or "").strip()
    end = str(args.get("end") or "").strip()
    limit = _clamp_int(args.get("limit"), default=30, minimum=1, maximum=100)
    cursor = str(args.get("cursor") or "").strip()

    if target_type == "conversation":
        c_args = ["--group", target_id, "--limit", str(limit)]
        if start:
            c_args.extend(["--start", start])
        if end:
            c_args.extend(["--end", end])
        if cursor:
            c_args.extend(["--page-token", cursor])
        raw = runner.run_json("chat", "+chat-messages", c_args, profile=profile)
        rows, next_cursor, has_more = _extract_items_and_cursor(
            raw, ("messages", "items", "results", "list")
        )
        if keyword:
            rows = _filter_messages_by_keyword(rows, keyword)
        return {
            "target_type": target_type,
            "id": target_id,
            "messages": rows[:limit],
            "count": len(rows[:limit]),
            "next_cursor": next_cursor,
            "has_more": has_more,
        }

    if target_type == "conversation_info":
        raw = runner.run_json("chat", "+conversation-info", ["--group", target_id], profile=profile)
        return {
            "target_type": target_type,
            "id": target_id,
            "info": raw,
        }

    if target_type == "doc":
        d_args = ["--node", target_id]
        if keyword:
            d_args.extend(["--scope", "keyword", "--keyword", keyword])
        else:
            d_args.extend(["--scope", "full"])
        raw = runner.run_json("doc", "+fetch", d_args, profile=profile)
        return {
            "target_type": target_type,
            "id": target_id,
            "document": raw,
        }

    # target_type == "minutes"
    eff_artifacts, artifact_list = _normalize_artifacts(args.get("artifacts"))
    detail = runner.run_json(
        "minutes",
        "+detail",
        ["--id", target_id, "--artifacts", eff_artifacts],
        profile=profile,
    )
    transcript_fallback_used = False
    transcript_fallback: Any = None
    errors: list[dict[str, str]] = []
    if "transcript" in artifact_list and not _has_non_empty_transcript(detail):
        transcript_fallback_used = True
        try:
            transcript_fallback = runner.run_json(
                "minutes",
                "+transcript",
                ["--id", target_id],
                profile=profile,
            )
        except DwsError as exc:
            errors.append({"source": "transcript", "error": str(exc), "category": exc.category, "reason": exc.reason})

    out: dict[str, Any] = {
        "target_type": target_type,
        "id": target_id,
        "artifacts": eff_artifacts,
        "detail": detail,
        "transcript_fallback_used": transcript_fallback_used,
    }
    if transcript_fallback is not None:
        out["transcript"] = transcript_fallback
    if keyword:
        needle = keyword.lower()
        snippets: list[str] = []
        for source_obj in (detail, transcript_fallback):
            if source_obj is None:
                continue
            text = source_obj if isinstance(source_obj, str) else json.dumps(source_obj, ensure_ascii=False)
            for line in text.splitlines():
                if needle in line.lower():
                    snippets.append(line.strip()[:240])
                    if len(snippets) >= 20:
                        break
        out["keyword_matches"] = snippets
    if errors:
        out["errors"] = errors
    return out


def _dispatch_tool(
    runner: Any,
    tool_name: str,
    arguments: Any,
    *,
    config_dir: Path | str,
    profile: str = "",
) -> tuple[str, bool]:
    args = arguments if isinstance(arguments, dict) else {}
    if tool_name not in {"dingtalk_search", "dingtalk_read"}:
        return json.dumps({"error": f"Unknown tool: {tool_name}"}, ensure_ascii=False), True
    try:
        eff_profile = _resolve_active_profile(runner, config_dir, explicit_profile=profile)
        if tool_name == "dingtalk_search":
            result = _dispatch_search(runner, args, profile=eff_profile)
        else:
            result = _dispatch_read(runner, args, profile=eff_profile)
        return json.dumps(result, ensure_ascii=False), False
    except DwsWriteBlockedError as exc:
        return json.dumps({"error": str(exc), "category": "blocked", "reason": "write_blocked"}, ensure_ascii=False), True
    except DwsError as exc:
        return json.dumps({"error": str(exc), **exc.to_dict()}, ensure_ascii=False), True
    except ValueError as exc:
        return json.dumps({"error": str(exc), "category": "validation"}, ensure_ascii=False), True


def handle_dingtalk_jsonrpc(
    runner: Any,
    msg: Any,
    *,
    config_dir: Path | str,
    profile: str = "",
) -> dict[str, Any] | None:
    """Handle one MCP JSON-RPC 2.0 request for the local read-only `wiki-dingtalk` server."""
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}

    method = msg.get("method")
    req_id = msg.get("id")
    is_notification = "id" not in msg or method == "notifications/initialized"
    if method == "notifications/initialized":
        return None
    if is_notification and isinstance(method, str) and method.startswith("notifications/"):
        return None

    if method == "initialize":
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        req_ver = str(params.get("protocolVersion") or "").strip()
        negotiated = req_ver if req_ver in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": __version__},
                "instructions": _SERVER_INSTRUCTIONS,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": DINGTALK_TOOLS_SPEC}}
    if method == "tools/call":
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        tname = str(params.get("name") or "").strip()
        targs = params.get("arguments")
        try:
            payload, is_err = _dispatch_tool(runner, tname, targs, config_dir=config_dir, profile=profile)
        except Exception as exc:  # noqa: BLE001
            payload = json.dumps({"error": f"Tool '{tname}' failed: {exc.__class__.__name__}: {exc}"}, ensure_ascii=False)
            is_err = True
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"content": [{"type": "text", "text": payload}], "isError": is_err},
        }

    if is_notification:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _write_stdout_json(obj: dict[str, Any]) -> None:
    payload = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8", errors="replace")
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(payload)
        buf.flush()
    else:
        sys.stdout.write(payload.decode("utf-8"))
        sys.stdout.flush()


def run_dingtalk_mcp_stdio(
    config_dir: Path | str,
    *,
    dws_home: Path | str | None = None,
) -> int:
    """Run the local-only read-only `wiki-dingtalk` stdio JSON-RPC MCP server."""
    os.environ["DWS_ALLOW_SEND"] = "0"
    cfg_dir = Path(config_dir).expanduser().resolve()
    bin_mgr = _make_binary_manager(cfg_dir, dws_home=dws_home)
    runner = DwsReadOnlyRunner(bin_mgr)
    write_lock = threading.Lock()

    def _send_json(obj: dict[str, Any]) -> None:
        with write_lock:
            _write_stdout_json(obj)

    while True:
        raw_line = sys.stdin.buffer.readline(MAX_STDIN_BYTES + 1)
        if not raw_line:
            break
        if len(raw_line) > MAX_STDIN_BYTES:
            _send_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Request line too large"}})
            continue
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            _send_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        try:
            resp = handle_dingtalk_jsonrpc(runner, msg, config_dir=cfg_dir)
        except Exception as exc:  # noqa: BLE001
            req_id = msg.get("id") if isinstance(msg, dict) else None
            if isinstance(msg, dict) and "id" not in msg:
                resp = None
            else:
                resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": f"Internal error: {exc.__class__.__name__}: {exc}"},
                }
        if resp is not None:
            _send_json(resp)
    return 0
