"""DingTalk group-chat read-only incremental sync engine for wiki-context.

Pure Python standard library only.
- Strict group-only filtering (``conversationType in {"group", "GROUP"}``); non-group
  and unknown-type conversations are dropped and counted in ``dm_skipped_count``.
- Primary fetch via ``chat message list-all`` with automatic fallback to
  ``chat +my-groups`` -> ``chat +chat-messages`` on entitlement/permission errors.
- Durable ``0600`` SQLite WAL state (``.dingtalk_wal.sqlite``) with dual-track cursors
  (5-minute overlap + periodic ``edit_lookback_days`` sweep) and zero line-number anchors.
- Retrieval-optimized Markdown shards under
  ``groups/<group_slug>/<YYYY-MM>/<YYYY-MM-DD>_<group_slug>_p01.md`` with 5-key/7-line
  non-colliding inner YAML, 4-line hard-quota ``_DOC_META_WHITELIST`` header,
  ``## 当日概览与关键数值`` inside ``body[:12000]``, topic-grouped H3 blocks (<= 130 lines),
  zero HTML comments, and 1.5 MiB soft / 1.8 MiB hard pre-append rolling shards.
- Opt-in ``redact_sensitive_text()`` executed ONLY when ``sensitive=True``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .config import VaultConfig
from .dingtalk_sync import (
    DEFAULT_REQUEST_INTERVAL,
    _CURSOR_KEYS,
    _aborted_epoch_report,
    _auth_precheck,
    _call_with_retry,
    _check_redaction_epoch,
    _escape_md_cell,
    _extract_list_and_completeness,
    _render_gfm_table,
    _sanitize_meta_value,
    _sanitize_segment,
    _unwrap_dict_payload,
    redact_sensitive_text,
)
from .dws_client import DwsError, DwsReadOnlyRunner
from .state_lock import atomic_write_text
from .sync import sync_vault
from .telemetry import apply_secret_scrub
from .time_utils import SHANGHAI_TZ, iso_shanghai, parse_iso_shanghai, today_shanghai

WAL_DB_FILENAME = ".dingtalk_wal.sqlite"
SOFT_SHARD_BYTES = int(1.5 * 1024 * 1024)  # 1.5 MiB
HARD_SHARD_BYTES = int(1.8 * 1024 * 1024)  # 1.8 MiB
OVERLAP_MS = 5 * 60 * 1000  # 5 minutes
TOPIC_GAP_MS = 30 * 60 * 1000  # 30 minutes
BURST_MERGE_MS = 120 * 1000  # 120 seconds
LOOKBACK_INTERVAL_SEC = 86400.0  # 1 day
MAX_TOPIC_BODY_LINES = 108  # keeps H3 heading + body <= 110 (well under TARGET_CHUNK_LINES=130)
MAX_CURSOR_PAGES = 500
CHAT_SYNC_WINDOW_DAYS = 14
CHAT_SYNC_WINDOW_MS = CHAT_SYNC_WINDOW_DAYS * 86400 * 1000
_GROUP_TYPE_TOKENS = frozenset({"group", "groupchat", "group_chat", "2"})
_DM_TYPE_TOKENS = frozenset(
    {"dm", "direct", "single", "singlechat", "single_chat", "p2p", "one_to_one", "private", "1"}
)
_SINGLE_CHAT_KEYS = ("singleChat", "single_chat", "isSingleChat")
_ENTITLEMENT_KEYWORDS = (
    "permission",
    "entitle",
    "forbidden",
    "unauthorized",
    "no access",
    "not allowed",
    "unsupported",
    "unknown command",
    "unknown subcommand",
    "invalid subcommand",
    "not found",
    "403",
    "无权限",
    "权限不足",
    "未开通",
    "不支持",
)
_NOISE_BRACKET_RE = re.compile(r"^(?:\[[^\[\]]{1,6}\]\s*){1,3}$")
_SYSTEM_NOISE_RE = re.compile(
    r"(?:加入了群聊|退出了群聊|被移出了群聊|撤回了.*消息|已读\s*\d*|邀请.+加入了群聊)$"
)
_AT_ALL_RE = re.compile(r"(?:@all\b|@所有人)", re.IGNORECASE)
_VERSION_TOKEN_RE = re.compile(r"\bv\d+\.\d+(?:\.\d+)?(?:-[A-Za-z0-9.]+)?\b", re.I)
_AMOUNT_TOKEN_RE = re.compile(r"(?:¥|\$|￥)\s*\d+(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?\s*(?:万元|亿元|元|人天|GB|TB|MiB|GiB|ms|%)")
_TICKET_TOKEN_RE = re.compile(r"\b(?:[A-Z]{2,8}-\d{2,6}|#\d{2,6})\b")
_DATE_TOKEN_RE = re.compile(r"\b20\d{2}[-/]\d{1,2}[-/]\d{1,2}\b")
_MODEL_TOKEN_RE = re.compile(r"\b(?:GPT|Claude|Gemini|Qwen|DeepSeek|Llama|YOLO|千机)[-A-Za-z0-9.]*\b", re.I)
_INNER_REDACTION_COUNT_RE = re.compile(r"(?m)^redaction_count:\s*(\d+)\s*$")


def _open_wal_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if not db_path.exists() and os.name != "nt":
        try:
            fd = os.open(str(db_path), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(fd)
        except FileExistsError:
            pass
        except OSError:
            pass
    con = sqlite3.connect(str(db_path), timeout=5.0, check_same_thread=False)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("PRAGMA busy_timeout=5000")
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                conversation_id TEXT NOT NULL,
                msg_id TEXT NOT NULL,
                shard_rel TEXT NOT NULL DEFAULT '',
                section_key TEXT NOT NULL DEFAULT '',
                edit_version INTEGER NOT NULL DEFAULT 0,
                recalled INTEGER NOT NULL DEFAULT 0,
                content_hash TEXT NOT NULL DEFAULT '',
                sent_ms INTEGER NOT NULL DEFAULT 0,
                sender TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL DEFAULT '',
                reply_quote TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (conversation_id, msg_id)
            )
            """
        )
        con.execute("CREATE INDEX IF NOT EXISTS idx_dt_msg_conv_ts ON messages(conversation_id, sent_ms)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_dt_msg_shard ON messages(shard_rel)")
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS cursors (
                scope_key TEXT PRIMARY KEY,
                high_water_ms INTEGER NOT NULL DEFAULT 0,
                last_cursor TEXT NOT NULL DEFAULT '',
                last_lookback_at REAL NOT NULL DEFAULT 0.0,
                fetch_mode TEXT NOT NULL DEFAULT 'list_all',
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                conversation_id TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                slug TEXT NOT NULL DEFAULT '',
                conversation_type TEXT NOT NULL DEFAULT '',
                member_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS digest_runs (
                run_id TEXT PRIMARY KEY,
                digest_rel TEXT NOT NULL DEFAULT '',
                scope_type TEXT NOT NULL DEFAULT '',
                scope_key TEXT NOT NULL DEFAULT '',
                period_key TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '',
                source_count INTEGER NOT NULL DEFAULT 0,
                source_anchors_json TEXT NOT NULL DEFAULT '[]',
                redacted_epoch INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        con.commit()
        if os.name != "nt":
            try:
                os.chmod(db_path, 0o600)
            except OSError:
                pass
        return con
    except Exception:
        con.close()
        raise


def _parse_ts_ms(raw: Any) -> int:
    if raw is None or raw == "":
        return 0
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= 0:
            return 0
        return int(val if val >= 1e12 else val * 1000.0)
    s = str(raw).strip()
    if not s:
        return 0
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        try:
            val = float(s)
            if val <= 0:
                return 0
            return int(val if val >= 1e12 else val * 1000.0)
        except ValueError:
            return 0
    parsed = parse_iso_shanghai(s)
    if parsed is not None:
        return int(parsed.timestamp() * 1000.0)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=SHANGHAI_TZ)
            return int(dt.timestamp() * 1000.0)
        except ValueError:
            continue
    return 0


def _ms_to_dt(ms: int) -> datetime:
    if ms <= 0:
        return datetime.now(SHANGHAI_TZ)
    return datetime.fromtimestamp(ms / 1000.0, tz=SHANGHAI_TZ)


def _extract_next_cursor(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    holders: list[dict[str, Any]] = [payload]
    for ck in ("data", "result"):
        sub = payload.get(ck)
        if isinstance(sub, dict):
            holders.append(sub)
    for h in holders:
        for meta_key in ("meta", "pagination", "paging"):
            m = h.get(meta_key)
            if isinstance(m, dict):
                holders.append(m)
                pag = m.get("pagination")
                if isinstance(pag, dict):
                    holders.append(pag)
    has_more_false_or_exhausted = any(
        h.get("hasMore") is False or h.get("has_more") is False or h.get("sourceExhausted") is True
        for h in holders
    )
    has_more_true_or_truncated = any(
        h.get("hasMore") is True
        or h.get("has_more") is True
        or h.get("truncated") is True
        or h.get("isTruncated") is True
        for h in holders
    )
    if has_more_false_or_exhausted and not has_more_true_or_truncated:
        return ""
    for h in holders:
        for k in ("nextCursor", "next_cursor", "nextPageToken", "next_page_token", "next_token", "nextToken", "cursor"):
            raw_val = h.get(k)
            if raw_val is None or isinstance(raw_val, bool):
                continue
            val = str(raw_val).strip()
            if val and val != "0":
                return val
    return ""


def _is_entitlement_error(exc: Exception) -> bool:
    if isinstance(exc, DwsError):
        cat = exc.category.lower()
        reason = exc.reason.lower()
        msg = str(exc).lower()
        if cat in {"auth", "permission"} and ("expired" not in reason and "auth_required" not in reason):
            return True
        hay = f"{cat} {reason} {msg}"
    else:
        hay = str(exc).lower()
    return any(kw in hay for kw in _ENTITLEMENT_KEYWORDS)


def _is_auth_expired_error(exc: Exception) -> bool:
    if not isinstance(exc, DwsError):
        return False
    cat = exc.category.lower()
    reason = exc.reason.lower()
    return cat == "auth" and ("expired" in reason or "auth_required" in reason)


def _split_time_windows(
    start_ms: int,
    end_ms: int,
    *,
    window_ms: int = CHAT_SYNC_WINDOW_MS,
) -> list[tuple[int, int]]:
    if end_ms <= start_ms or window_ms <= 0 or (end_ms - start_ms) <= window_ms:
        return [(start_ms, end_ms)]
    windows: list[tuple[int, int]] = []
    cur = start_ms
    while cur < end_ms:
        nxt = min(end_ms, cur + window_ms)
        windows.append((cur, nxt))
        cur = nxt
    return windows


def _extract_conv_type(obj: dict[str, Any]) -> str:
    for skey in _SINGLE_CHAT_KEYS:
        if skey in obj and isinstance(obj[skey], bool):
            return "dm" if obj[skey] else "group"
    for k in ("conversationType", "conversation_type", "chatType", "chat_type", "convType", "groupType", "type"):
        val = obj.get(k)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _is_explicit_dm_type(raw_type: str) -> bool:
    return raw_type.strip().lower() in _DM_TYPE_TOKENS


def _is_group_type(raw_type: str) -> bool:
    norm = raw_type.strip().lower()
    if not norm or norm in _DM_TYPE_TOKENS:
        return False
    return norm in _GROUP_TYPE_TOKENS or norm.endswith("_group")


def list_dingtalk_groups(
    runner: DwsReadOnlyRunner,
    *,
    profile: str,
    request_interval: float = DEFAULT_REQUEST_INTERVAL,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """List DingTalk group conversations visible to ``profile`` (strictly excluding DMs)."""
    _auth_precheck(runner, profile)
    groups: list[dict[str, Any]] = []
    seen: set[str] = set()
    cursor = ""
    seen_cursors: set[str] = set()
    all_complete = False
    for _page in range(MAX_CURSOR_PAGES):
        args = ["--cursor", cursor] if cursor else []
        payload = _call_with_retry(
            runner,
            "chat",
            "+my-groups",
            args,
            profile=profile,
            request_interval=request_interval,
            sleep_fn=sleep_fn,
        )
        batch, complete = _extract_list_and_completeness(
            payload,
            ("groups", "conversations", "items", "list", "chats"),
        )
        for item in batch:
            cid = str(
                item.get("conversationId")
                or item.get("openConversationId")
                or item.get("conversation_id")
                or item.get("groupId")
                or item.get("id")
                or ""
            ).strip()
            if not cid or cid in seen:
                continue
            raw_type = _extract_conv_type(item)
            if _is_explicit_dm_type(raw_type):
                continue
            if raw_type and not _is_group_type(raw_type) and raw_type.upper() != "UNKNOWN_TYPE":
                continue
            seen.add(cid)
            name = str(
                item.get("name") or item.get("title") or item.get("groupName") or item.get("conversationName") or cid[-8:]
            ).strip()
            mc_raw = item.get("memberCount")
            if mc_raw is None:
                mc_raw = item.get("member_count")
            entry: dict[str, Any] = {
                "conversation_id": cid,
                "name": name,
                "conversation_type": "group",
            }
            if not _is_group_type(raw_type):
                entry["type_verified"] = False
            if mc_raw is not None:
                try:
                    entry["member_count"] = max(0, int(mc_raw))
                except (TypeError, ValueError):
                    pass
            groups.append(entry)
        nxt = _extract_next_cursor(payload)
        if complete and not nxt:
            all_complete = True
            break
        if nxt and nxt not in seen_cursors:
            seen_cursors.add(nxt)
            cursor = nxt
            continue
        all_complete = complete and not nxt
        break
    return {"groups": groups, "complete": all_complete}


def _extract_sender(item: dict[str, Any]) -> str:
    for k in ("senderName", "senderNick", "fromName", "authorName"):
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    sender_obj = item.get("sender")
    if isinstance(sender_obj, dict):
        for k in ("name", "nick", "displayName", "userName", "userId"):
            v = sender_obj.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    elif isinstance(sender_obj, str) and sender_obj.strip():
        return sender_obj.strip()
    uid = str(item.get("senderId") or item.get("fromUserId") or "").strip()
    return uid or "未知"


def _extract_body(item: dict[str, Any]) -> str:
    msg_type = str(item.get("msgType") or item.get("messageType") or "").strip().lower()
    raw = item.get("body")
    if raw is None:
        txt_val = item.get("text")
        if isinstance(txt_val, str) and txt_val.strip():
            raw = txt_val
        elif item.get("content") is not None:
            raw = item.get("content")
        else:
            raw = txt_val
    if isinstance(raw, dict):
        for k in ("text", "markdown", "content", "title"):
            v = raw.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        fname = str(raw.get("fileName") or raw.get("filename") or raw.get("name") or "").strip()
        if msg_type in {"image", "picture", "photo"}:
            return "[图片]"
        if msg_type in {"file", "attachment"} or fname:
            return f"[文件: {fname or '未命名'}]"
        if msg_type in {"audio", "voice"}:
            return "[语音]"
        if msg_type in {"video"}:
            return "[视频]"
        return "[附件]"
    txt = str(raw or "").strip()
    if not txt:
        if msg_type in {"image", "picture", "photo"}:
            return "[图片]"
        if msg_type in {"file", "attachment"}:
            return "[文件]"
        if msg_type in {"audio", "voice"}:
            return "[语音]"
        if msg_type in {"video"}:
            return "[视频]"
    return txt


def _extract_reply_quote(item: dict[str, Any]) -> str:
    q = item.get("replyQuote") or item.get("replyTo") or item.get("quote") or item.get("quotedMessage")
    if isinstance(q, dict):
        sender = str(q.get("senderName") or q.get("sender") or "").strip()
        text = str(q.get("text") or q.get("content") or q.get("body") or "").strip()
        if text:
            return f"{sender}: {text}" if sender else text
    elif isinstance(q, str) and q.strip():
        return q.strip()
    return ""


def _is_recalled_msg(item: dict[str, Any]) -> bool:
    if item.get("recalled") is True or item.get("isRecalled") is True or item.get("recall") is True:
        return True
    st = str(item.get("status") or item.get("state") or "").strip().lower()
    if st in {"recalled", "deleted", "revoked"}:
        return True
    mt = str(item.get("msgType") or item.get("messageType") or "").strip().lower()
    return mt == "recall"


def _is_noise_message(msg: dict[str, Any]) -> bool:
    if msg.get("recalled"):
        return False
    body = str(msg.get("body") or "").strip()
    if _AT_ALL_RE.search(body):
        return False
    msg_type = str(msg.get("msg_type") or "").strip().lower()
    if msg_type in {"system", "read_receipt", "typing"}:
        return True
    if not body:
        return True
    if _NOISE_BRACKET_RE.fullmatch(body):
        return True
    if len(body) <= 40 and _SYSTEM_NOISE_RE.search(body):
        return True
    return False


def _msg_content_hash(*, recalled: bool, sender: str, body: str, reply_quote: str) -> str:
    raw = f"{1 if recalled else 0}|{sender}|{body}|{reply_quote}"
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()


def _extract_key_tokens(messages: list[dict[str, Any]]) -> list[str]:
    joined = "\n".join(str(m.get("body") or "") for m in messages if not m.get("recalled"))
    if not joined:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for pat in (_VERSION_TOKEN_RE, _MODEL_TOKEN_RE, _TICKET_TOKEN_RE, _AMOUNT_TOKEN_RE, _DATE_TOKEN_RE):
        for m in pat.finditer(joined):
            tok = re.sub(r"\s+", "", m.group(0))
            if tok and tok not in seen:
                seen.add(tok)
                found.append(tok)
            if len(found) >= 16:
                return found
    return found


def _topic_snippet(body: str, max_len: int = 24) -> str:
    first_ln = ""
    for ln in str(body or "").splitlines():
        s = re.sub(r"\s+", " ", ln).strip()
        if s:
            first_ln = s
            break
    if not first_ln:
        return "群聊讨论"
    return first_ln[:max_len].rstrip()


def _build_topic_blocks(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group messages into topic windows (>=30min gap), merge same-sender <=120s bursts, split <=110 lines."""
    ordered = sorted(messages, key=lambda m: (int(m["sent_ms"]), str(m["msg_id"])))
    if not ordered:
        return []

    raw_topics: list[list[dict[str, Any]]] = []
    cur_topic: list[dict[str, Any]] = []
    prev_ms = 0
    for m in ordered:
        ts_ms = int(m["sent_ms"])
        if cur_topic and ts_ms - prev_ms >= TOPIC_GAP_MS:
            raw_topics.append(cur_topic)
            cur_topic = []
        cur_topic.append(m)
        prev_ms = ts_ms
    if cur_topic:
        raw_topics.append(cur_topic)

    blocks: list[dict[str, Any]] = []
    for t_idx, t_msgs in enumerate(raw_topics, start=1):
        # Merge consecutive same-sender non-recalled bursts within <= 120s
        entries: list[dict[str, Any]] = []
        for m in t_msgs:
            is_rec = bool(m["recalled"])
            sender = str(m["sender"])
            ts_ms = int(m["sent_ms"])
            hm = _ms_to_dt(ts_ms).strftime("%H:%M")
            body = str(m["body"] or "").strip()
            quote = str(m["reply_quote"] or "").strip()
            if (
                entries
                and not is_rec
                and not entries[-1]["recalled"]
                and entries[-1]["sender"] == sender
                and not quote
                and ts_ms - entries[-1]["last_ms"] <= BURST_MERGE_MS
            ):
                entries[-1]["lines"].extend(body.splitlines() or [body])
                entries[-1]["msg_ids"].append(str(m["msg_id"]))
                entries[-1]["last_ms"] = ts_ms
            else:
                if is_rec:
                    rendered_lines = [f"- **{hm} {sender}**：[消息已撤回 {hm}]"]
                else:
                    body_lines = [ln.rstrip() for ln in body.splitlines()] or [body]
                    rendered_lines = []
                    if quote:
                        q_short = re.sub(r"\s+", " ", quote)[:120]
                        rendered_lines.append(f"> 引用：{q_short}")
                    rendered_lines.append(f"- **{hm} {sender}**：{body_lines[0]}")
                    for cont in body_lines[1:]:
                        rendered_lines.append(f"  {cont}")
                entries.append(
                    {
                        "sender": sender,
                        "recalled": is_rec,
                        "first_ms": ts_ms,
                        "last_ms": ts_ms,
                        "hm": hm,
                        "lines": rendered_lines,
                        "msg_ids": [str(m["msg_id"])],
                        "topic_seed": f"[消息已撤回 {hm}]" if is_rec else body,
                    }
                )

        # Render into chunks strictly <= MAX_TOPIC_BODY_LINES (so heading + blank + body <= 110 <= 130)
        start_hm = _ms_to_dt(int(t_msgs[0]["sent_ms"])).strftime("%H:%M")
        end_hm = _ms_to_dt(int(t_msgs[-1]["sent_ms"])).strftime("%H:%M")
        speakers: list[str] = []
        seen_spk: set[str] = set()
        for m in t_msgs:
            sp = str(m["sender"])
            if sp and sp not in seen_spk:
                seen_spk.add(sp)
                speakers.append(sp)
        spk_str = ", ".join(speakers[:3])
        if len(speakers) > 3:
            spk_str += f" +{len(speakers) - 3}"
        base_seed = next((e["topic_seed"] for e in entries if not e["recalled"]), entries[0]["topic_seed"])
        base_title = _topic_snippet(base_seed)

        part_chunks: list[dict[str, Any]] = []
        cur_lines: list[str] = []
        cur_ids: list[str] = []
        for entry in entries:
            e_lines: list[str] = list(entry["lines"])
            # Guard against single oversized message exceeding MAX_TOPIC_BODY_LINES
            while len(e_lines) > MAX_TOPIC_BODY_LINES:
                if cur_lines:
                    part_chunks.append({"lines": cur_lines, "msg_ids": cur_ids})
                    cur_lines = []
                    cur_ids = []
                part_chunks.append({"lines": e_lines[:MAX_TOPIC_BODY_LINES], "msg_ids": list(entry["msg_ids"])})
                e_lines = e_lines[MAX_TOPIC_BODY_LINES:]
            if cur_lines and len(cur_lines) + len(e_lines) > MAX_TOPIC_BODY_LINES:
                part_chunks.append({"lines": cur_lines, "msg_ids": cur_ids})
                cur_lines = []
                cur_ids = []
            cur_lines.extend(e_lines)
            cur_ids.extend(entry["msg_ids"])
        if cur_lines:
            part_chunks.append({"lines": cur_lines, "msg_ids": cur_ids})

        for p_idx, pc in enumerate(part_chunks, start=1):
            cont_sfx = f" (续{p_idx - 1})" if p_idx > 1 else ""
            sec_key = f"t{t_idx:03d}_p{p_idx:02d}"
            heading = f"### {start_hm}–{end_hm} {base_title}{cont_sfx} [{spk_str}]"
            blocks.append(
                {
                    "section_key": sec_key,
                    "heading": heading,
                    "range": f"{start_hm}–{end_hm}",
                    "title": f"{base_title}{cont_sfx}",
                    "speakers": speakers,
                    "msg_ids": list(dict.fromkeys(pc["msg_ids"])),
                    "msg_count": len(set(pc["msg_ids"])),
                    "body": "\n".join(pc["lines"]),
                }
            )
    return blocks


def _format_source_author(speakers: list[str]) -> str:
    if not speakers:
        return "未知"
    if len(speakers) <= 2:
        return ", ".join(speakers)
    return f"{speakers[0]}, {speakers[1]} (+{len(speakers) - 2})"


def _render_shard_markdown(
    *,
    conversation_id: str,
    group_name: str,
    date_str: str,
    shard_num: int,
    blocks: list[dict[str, Any]],
    shard_messages: list[dict[str, Any]],
    redaction_count: int,
) -> str:
    ordered = sorted(shard_messages, key=lambda m: (int(m["sent_ms"]), str(m["msg_id"])))
    last_ms = max((int(m["sent_ms"]) for m in ordered), default=0)
    source_mtime = iso_shanghai(_ms_to_dt(last_ms)) if last_ms > 0 else iso_shanghai()

    spk_counts = Counter(str(m["sender"]) for m in ordered if str(m.get("sender") or "").strip())
    active_speakers = [name for name, _cnt in spk_counts.most_common()]
    yaml_author = _format_source_author(active_speakers)
    recalled_cnt = sum(1 for m in ordered if m.get("recalled"))

    # Hard-quota 4-line header (worst-case <= 106 chars even for 25-char Chinese group names)
    group_trunc = _sanitize_meta_value(group_name, max_len=16, fallback="群聊")
    author_trunc = _sanitize_meta_value(
        ", ".join(active_speakers[:2]) if active_speakers else "未知",
        max_len=12,
        fallback="未知",
    )
    cid_tail8 = re.sub(r"[^A-Za-z0-9_-]", "", str(conversation_id or ""))[-8:] or str(conversation_id or "")[-8:]
    mmdd = date_str[5:7] + date_str[8:10] if len(date_str) >= 10 else "0101"
    shard_tag = f"p{shard_num:02d}"
    h1_group = _sanitize_meta_value(group_name, max_len=60, fallback="群聊")

    start_hm = _ms_to_dt(int(ordered[0]["sent_ms"])).strftime("%H:%M") if ordered else "00:00"
    end_hm = _ms_to_dt(int(ordered[-1]["sent_ms"])).strftime("%H:%M") if ordered else "00:00"
    key_tokens = _extract_key_tokens(ordered)

    # 5-key / 7-line non-colliding inner YAML + blank + H1 + blank + 4-line header = 14 lines (<= 15)
    parts: list[str] = [
        "---",
        "source_type: dingtalk_chat",
        f"source_mtime: {json.dumps(source_mtime, ensure_ascii=False)}",
        f"source_author: {json.dumps(_sanitize_meta_value(yaml_author, max_len=48, fallback='未知'), ensure_ascii=False)}",
        f"conversation_id: {json.dumps(str(conversation_id or ''), ensure_ascii=False)}",
        f"redaction_count: {int(redaction_count)}",
        "---",
        "",
        f"# {date_str} {h1_group} 讨论归档 ({shard_tag})",
        "",
        f"- 来源: 钉钉群·{group_trunc}",
        f"- 日期: {date_str}",
        f"- 作者: {author_trunc}",
        f"- 编号: {cid_tail8}-{mmdd}-{shard_tag}",
        "",
        "## 当日概览与关键数值",
        "",
        f"- 时段：{start_hm}–{end_hm}",
        f"- 消息数：{len(ordered)}（撤回：{recalled_cnt}）",
        f"- 活跃成员：{'、'.join(active_speakers[:10]) or '未知'}",
    ]
    if key_tokens:
        parts.append(f"- 关键数值/标识：{'、'.join(key_tokens)}")

    top_rows = [["时段", "议题摘要", "发言人", "消息数"]]
    for blk in blocks[:10]:
        sp_short = "、".join(blk["speakers"][:3]) + (f" 等{len(blk['speakers'])}人" if len(blk["speakers"]) > 3 else "")
        top_rows.append(
            [
                _escape_md_cell(blk["range"]),
                _escape_md_cell(blk["title"]),
                _escape_md_cell(sp_short or "-"),
                str(blk["msg_count"]),
            ]
        )
    parts.extend(["", _render_gfm_table(top_rows), "", "## 话题与时间线"])
    for blk in blocks:
        parts.extend(["", blk["heading"], "", blk["body"]])

    return "\n".join(parts).rstrip() + "\n"


def _partition_blocks_into_shards(
    *,
    conversation_id: str,
    group_name: str,
    date_str: str,
    blocks: list[dict[str, Any]],
    msg_by_id: dict[str, dict[str, Any]],
    redaction_count: int,
) -> list[tuple[int, str, list[dict[str, Any]]]]:
    """Split topic blocks into shards respecting 1.5 MiB soft / 1.8 MiB hard pre-append limits."""
    shards: list[tuple[int, str, list[dict[str, Any]]]] = []
    cur_blocks: list[dict[str, Any]] = []
    shard_num = 1

    def _msgs_for_blocks(blks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        ids = {mid for b in blks for mid in b["msg_ids"]}
        return [msg_by_id[mid] for mid in ids if mid in msg_by_id]

    for blk in blocks:
        cand_blocks = [*cur_blocks, blk]
        cand_md = _render_shard_markdown(
            conversation_id=conversation_id,
            group_name=group_name,
            date_str=date_str,
            shard_num=shard_num,
            blocks=cand_blocks,
            shard_messages=_msgs_for_blocks(cand_blocks),
            redaction_count=redaction_count,
        )
        cand_bytes = len(cand_md.encode("utf-8"))
        if cur_blocks and (cand_bytes > SOFT_SHARD_BYTES or cand_bytes > HARD_SHARD_BYTES):
            final_md = _render_shard_markdown(
                conversation_id=conversation_id,
                group_name=group_name,
                date_str=date_str,
                shard_num=shard_num,
                blocks=cur_blocks,
                shard_messages=_msgs_for_blocks(cur_blocks),
                redaction_count=redaction_count,
            )
            shards.append((shard_num, final_md, cur_blocks))
            shard_num += 1
            cur_blocks = [blk]
        else:
            cur_blocks = cand_blocks

    if cur_blocks:
        final_md = _render_shard_markdown(
            conversation_id=conversation_id,
            group_name=group_name,
            date_str=date_str,
            shard_num=shard_num,
            blocks=cur_blocks,
            shard_messages=_msgs_for_blocks(cur_blocks),
            redaction_count=redaction_count,
        )
        shards.append((shard_num, final_md, cur_blocks))
    return shards


def _resolve_group_type(
    runner: DwsReadOnlyRunner,
    *,
    profile: str,
    conversation_id: str,
    cached_types: dict[str, str],
    request_interval: float,
    sleep_fn: Callable[[float], None],
) -> tuple[str, str]:
    """Return ``(conversation_type, conversation_name)`` checking cache then ``chat +conversation-info``."""
    cached = cached_types.get(conversation_id, "")
    if cached:
        return cached, ""
    try:
        info_payload = _call_with_retry(
            runner,
            "chat",
            "+conversation-info",
            ["--group", conversation_id],
            profile=profile,
            request_interval=request_interval,
            sleep_fn=sleep_fn,
        )
        obj = _unwrap_dict_payload(info_payload)
        if isinstance(obj.get("conversationInfo"), dict):
            conv_obj = obj["conversationInfo"]
        elif isinstance(obj.get("conversation"), dict):
            conv_obj = obj["conversation"]
        else:
            conv_obj = obj
        ctype = _extract_conv_type(conv_obj)
        cname = str(
            conv_obj.get("title") or conv_obj.get("name") or conv_obj.get("conversationName") or ""
        ).strip()
        if ctype:
            cached_types[conversation_id] = ctype
        return ctype, cname
    except Exception:
        return "", ""


def _extract_list_all_messages_and_completeness(payload: Any) -> tuple[list[dict[str, Any]], bool]:
    if not isinstance(payload, dict):
        return _extract_list_and_completeness(payload, ("messages", "items", "list", "records"))
    holders: list[dict[str, Any]] = [payload]
    for container_key in ("data", "result"):
        sub = payload.get(container_key)
        if isinstance(sub, dict):
            holders.append(sub)
    conv_list: list[Any] | None = None
    for holder in holders:
        cand = holder.get("conversationMessagesList")
        if isinstance(cand, list):
            conv_list = cand
            break
    if conv_list is None:
        return _extract_list_and_completeness(payload, ("messages", "items", "list", "records"))

    items: list[dict[str, Any]] = []
    for conv in conv_list:
        if not isinstance(conv, dict):
            continue
        parent_cid = str(
            conv.get("openConversationId") or conv.get("conversationId") or conv.get("conversation_id") or ""
        ).strip()
        parent_title = str(
            conv.get("title") or conv.get("conversationTitle") or conv.get("conversationName") or conv.get("name") or ""
        ).strip()
        parent_single: bool | None = None
        for skey in _SINGLE_CHAT_KEYS:
            if skey in conv and isinstance(conv[skey], bool):
                parent_single = conv[skey]
                break
        msgs = conv.get("messages")
        if not isinstance(msgs, list):
            continue
        for msg in msgs:
            if not isinstance(msg, dict):
                continue
            enriched = dict(msg)
            if parent_cid:
                if not str(enriched.get("openConversationId") or "").strip():
                    enriched["openConversationId"] = parent_cid
                if not str(enriched.get("conversationId") or "").strip():
                    enriched["conversationId"] = parent_cid
            if parent_title and not str(enriched.get("conversationTitle") or "").strip():
                enriched["conversationTitle"] = parent_title
            if parent_single is not None and not any(
                k in enriched and isinstance(enriched[k], bool) for k in _SINGLE_CHAT_KEYS
            ):
                enriched["singleChat"] = parent_single
            items.append(enriched)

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
        h_paging = holder.get("paging")
        if isinstance(h_paging, dict):
            inspect_objs.append(h_paging)

    has_more_true = any(obj.get("hasMore") is True or obj.get("has_more") is True for obj in inspect_objs)
    has_more_false = any(obj.get("hasMore") is False or obj.get("has_more") is False for obj in inspect_objs)
    source_exhausted = any(obj.get("sourceExhausted") is True for obj in inspect_objs)

    explicit_complete = has_more_false or source_exhausted
    has_blocker = has_more_true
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
        if not (has_more_false or source_exhausted):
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


def _fetch_messages_list_all(
    runner: DwsReadOnlyRunner,
    *,
    profile: str,
    start_iso: str,
    end_iso: str,
    request_interval: float,
    sleep_fn: Callable[[float], None],
    on_page: Callable[[int, int], None] | None = None,
    partial_out: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    items: list[dict[str, Any]] = []
    cursor = ""
    seen_cursors: set[str] = set()
    complete_all = False
    for _page in range(MAX_CURSOR_PAGES):
        if cursor:
            args = ["list-all", "--start", start_iso, "--end", end_iso, "--limit", "100", "--cursor", cursor, "--no-reactions"]
        else:
            args = ["list-all", "--start", start_iso, "--end", end_iso, "--limit", "100", "--no-reactions"]
        payload = _call_with_retry(
            runner,
            "chat",
            "message",
            args,
            profile=profile,
            request_interval=request_interval,
            sleep_fn=sleep_fn,
        )
        batch, comp = _extract_list_all_messages_and_completeness(payload)
        items.extend(batch)
        if partial_out is not None:
            partial_out.extend(batch)
        if on_page is not None:
            try:
                on_page(_page + 1, len(items))
            except Exception:
                pass
        nxt = _extract_next_cursor(payload)
        if comp and not nxt:
            complete_all = True
            break
        if nxt and nxt not in seen_cursors:
            seen_cursors.add(nxt)
            cursor = nxt
            continue
        complete_all = comp and not nxt
        break
    return items, complete_all


def _fetch_messages_for_group(
    runner: DwsReadOnlyRunner,
    *,
    profile: str,
    conversation_id: str,
    start_iso: str,
    end_iso: str,
    request_interval: float,
    sleep_fn: Callable[[float], None],
    on_page: Callable[[int, int], None] | None = None,
    partial_out: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    items: list[dict[str, Any]] = []
    cursor = ""
    seen_cursors: set[str] = set()
    complete_all = False
    for _page in range(MAX_CURSOR_PAGES):
        if cursor:
            args = [
                "--group", conversation_id,
                "--start", start_iso,
                "--end", end_iso,
                "--limit", "100",
                "--page-token", cursor,
                "--no-reactions",
            ]
        else:
            args = [
                "--group", conversation_id,
                "--start", start_iso,
                "--end", end_iso,
                "--limit", "100",
                "--no-reactions",
            ]
        payload = _call_with_retry(
            runner,
            "chat",
            "+chat-messages",
            args,
            profile=profile,
            request_interval=request_interval,
            sleep_fn=sleep_fn,
        )
        batch, comp = _extract_list_and_completeness(payload, ("messages", "items", "list", "records"))
        items.extend(batch)
        if partial_out is not None:
            partial_out.extend(batch)
        if on_page is not None:
            try:
                on_page(_page + 1, len(items))
            except Exception:
                pass
        nxt = _extract_next_cursor(payload)
        if comp and not nxt:
            complete_all = True
            break
        if nxt and nxt not in seen_cursors:
            seen_cursors.add(nxt)
            cursor = nxt
            continue
        complete_all = comp and not nxt
        break
    return items, complete_all


def sync_dingtalk_chat_to_vault(
    runner: DwsReadOnlyRunner,
    *,
    profile: str,
    vault_dir: Path,
    chat_scope_mode: str = "allowlist",
    conversation_ids: tuple[str, ...] | list[str] = (),
    vault_name: str = "",
    config_dir: Path | None = None,
    force: bool = False,
    sensitive: bool = False,
    expected_redaction_epoch: int | None = None,
    request_interval: float = DEFAULT_REQUEST_INTERVAL,
    sleep_fn: Callable[[float], None] = time.sleep,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    skip_vault_index: bool = False,
    edit_lookback_days: int = 7,
) -> dict[str, Any]:
    """Incrementally mirror DingTalk group chats into a local read-only vault with SQLite WAL."""
    _auth_precheck(runner, profile)

    vdir = Path(vault_dir).expanduser().resolve()
    scope_mode = chat_scope_mode if chat_scope_mode in {"allowlist", "all_groups"} else "allowlist"
    allow_ids = tuple(sorted({str(cid).strip() for cid in conversation_ids if str(cid).strip()}))
    allow_set = set(allow_ids)
    scope_key = f"{scope_mode}:{','.join(allow_ids)}" if scope_mode == "allowlist" else "all_groups"

    if not _check_redaction_epoch(vdir, expected_redaction_epoch):
        return _aborted_epoch_report("dingtalk_chat", scope_key, expected_epoch=int(expected_redaction_epoch or 0))

    cfg = VaultConfig.load(vdir)
    sources_root = cfg.sources_root
    sources_root.mkdir(parents=True, exist_ok=True)
    sources_resolved = sources_root.resolve()
    wal_path = vdir / WAL_DB_FILENAME

    def _emit(payload: dict[str, Any]) -> None:
        if on_progress is None:
            return
        try:
            on_progress(payload)
        except Exception:
            pass

    now_dt = datetime.now(SHANGHAI_TZ)
    now_ms = int(now_dt.timestamp() * 1000.0)
    now_sec = now_dt.timestamp()
    lookback_days = max(1, min(365, int(edit_lookback_days)))
    end_iso = iso_shanghai(now_dt)

    with closing(_open_wal_db(wal_path)) as con:
        cur_row = con.execute(
            "SELECT high_water_ms, last_lookback_at FROM cursors WHERE scope_key = ?",
            (scope_key,),
        ).fetchone()
        high_water_ms = int(cur_row[0]) if cur_row else 0
        last_lookback_at = float(cur_row[1]) if cur_row else 0.0
        had_prior_synced = bool(con.execute("SELECT 1 FROM messages LIMIT 1").fetchone())

        conv_rows = con.execute(
            "SELECT conversation_id, name, slug, conversation_type FROM conversations"
        ).fetchall()
        conv_names: dict[str, str] = {str(r[0]): str(r[1]) for r in conv_rows if r[1]}
        conv_slugs: dict[str, str] = {str(r[0]): str(r[2]) for r in conv_rows if r[2]}
        conv_types: dict[str, str] = {str(r[0]): str(r[3]) for r in conv_rows if r[3]}

        did_lookback = False
        if force or high_water_ms <= 0:
            start_ms = max(0, now_ms - lookback_days * 86400 * 1000)
            did_lookback = True
        elif (now_sec - last_lookback_at) >= LOOKBACK_INTERVAL_SEC:
            routine_sweep_days = min(lookback_days, 7)
            start_ms = min(max(0, high_water_ms - OVERLAP_MS), max(0, now_ms - routine_sweep_days * 86400 * 1000))
            did_lookback = True
        else:
            start_ms = max(0, high_water_ms - OVERLAP_MS)
        start_iso = iso_shanghai(_ms_to_dt(start_ms))

        windows = _split_time_windows(start_ms, now_ms)
        _emit({"phase": "listing", "done": 0, "total": len(windows), "current": vault_name or "钉钉群聊"})

        fetch_mode = "list_all"
        per_group_latched = False
        cached_target_groups: list[dict[str, Any]] | None = None
        cached_fb_list_complete = True
        errors: list[dict[str, str]] = []
        dm_skipped_count = 0
        synced_count = 0
        skipped_count = 0
        shards_written = 0
        total_redactions_by_day: Counter[tuple[str, str]] = Counter()
        checkpoint_hw = high_water_ms
        all_prior_windows_clean = True
        all_windows_listing_complete = True
        abort_remaining_windows = False

        def _run_per_group_fallback(
            w_start_iso: str,
            w_end_iso: str,
            win_idx: int,
            w_label: str,
        ) -> tuple[list[dict[str, Any]], bool, list[dict[str, str]], bool]:
            nonlocal fetch_mode, dm_skipped_count, cached_target_groups, cached_fb_list_complete
            fetch_mode = "per_group_fallback"
            fb_msgs: list[dict[str, Any]] = []
            fb_errors: list[dict[str, str]] = []
            fb_abort = False

            if scope_mode == "allowlist":
                target_groups = [{"conversation_id": cid, "name": conv_names.get(cid, "")} for cid in allow_ids]
                fb_list_complete = True
            else:
                if cached_target_groups is None:
                    try:
                        g_res = list_dingtalk_groups(
                            runner,
                            profile=profile,
                            request_interval=request_interval,
                            sleep_fn=sleep_fn,
                        )
                        cached_target_groups = list(g_res.get("groups") or [])
                        cached_fb_list_complete = bool(g_res.get("complete", False))
                    except Exception as g_exc:
                        fb_errors.append({"conversation_id": scope_key, "error": apply_secret_scrub(str(g_exc))})
                        if _is_auth_expired_error(g_exc):
                            fb_abort = True
                        return fb_msgs, False, fb_errors, fb_abort
                target_groups = cached_target_groups
                fb_list_complete = cached_fb_list_complete

            fb_complete = fb_list_complete
            total_groups = len(target_groups)
            for g_idx, grp in enumerate(target_groups, start=1):
                if not _check_redaction_epoch(vdir, expected_redaction_epoch):
                    fb_complete = False
                    break
                cid = str(grp.get("conversation_id") or "").strip()
                if not cid:
                    continue
                g_type = _extract_conv_type(grp)
                g_name = str(grp.get("name") or conv_names.get(cid) or "").strip()
                if grp.get("type_verified") is False or not g_type or g_type.upper() == "UNKNOWN_TYPE":
                    g_type, looked_name = _resolve_group_type(
                        runner,
                        profile=profile,
                        conversation_id=cid,
                        cached_types=conv_types,
                        request_interval=request_interval,
                        sleep_fn=sleep_fn,
                    )
                    if looked_name and (not g_name or g_name == cid[-8:]):
                        g_name = looked_name
                if not _is_group_type(g_type):
                    dm_skipped_count += 1
                    continue
                conv_types[cid] = g_type
                if g_name:
                    conv_names[cid] = g_name

                g_partial: list[dict[str, Any]] = []
                g_display = g_name or cid[-8:]

                def _on_grp_page(page_num: int, item_cnt: int, _gd: str = g_display, _gi: int = g_idx) -> None:
                    _emit({
                        "phase": "listing",
                        "done": win_idx,
                        "total": len(windows),
                        "synced": synced_count,
                        "current": f"{w_label} 群 {_gi}/{total_groups} { _gd } 第{page_num}页（{item_cnt} 条）",
                    })

                def _enrich_group_msgs(raw_list: list[dict[str, Any]]) -> None:
                    for gm in raw_list:
                        if not isinstance(gm, dict):
                            continue
                        enriched = dict(gm)
                        enriched.setdefault("conversationId", cid)
                        enriched.setdefault("conversationType", g_type)
                        if g_name:
                            enriched.setdefault("conversationName", g_name)
                        fb_msgs.append(enriched)

                try:
                    _g_msgs, g_comp = _fetch_messages_for_group(
                        runner,
                        profile=profile,
                        conversation_id=cid,
                        start_iso=w_start_iso,
                        end_iso=w_end_iso,
                        request_interval=request_interval,
                        sleep_fn=sleep_fn,
                        on_page=_on_grp_page,
                        partial_out=g_partial,
                    )
                    if not g_comp:
                        fb_complete = False
                    _enrich_group_msgs(g_partial)
                except Exception as m_exc:
                    fb_complete = False
                    _enrich_group_msgs(g_partial)
                    fb_errors.append({"conversation_id": cid, "error": apply_secret_scrub(str(m_exc))})
                    if _is_auth_expired_error(m_exc):
                        fb_abort = True
                        break
            return fb_msgs, fb_complete, fb_errors, fb_abort

        def _flush_window_messages(raw_messages: list[dict[str, Any]]) -> tuple[bool, int, int]:
            nonlocal dm_skipped_count, synced_count, skipped_count, shards_written
            dirty_days: set[tuple[str, str]] = set()
            seen_batch_keys: set[tuple[str, str]] = set()
            win_max_sent_ms = 0
            win_shards_written = 0

            _emit({
                "phase": "fetching",
                "done": 0,
                "total": len(raw_messages),
                "synced": synced_count,
                "current": "",
            })

            for item in raw_messages:
                if not isinstance(item, dict):
                    continue
                cid = str(
                    item.get("conversationId")
                    or item.get("openConversationId")
                    or item.get("conversation_id")
                    or item.get("groupId")
                    or item.get("chatId")
                    or ""
                ).strip()
                if not cid:
                    dm_skipped_count += 1
                    continue
                if scope_mode == "allowlist" and cid not in allow_set:
                    continue

                raw_type = _extract_conv_type(item)
                if not raw_type or raw_type.upper() == "UNKNOWN_TYPE":
                    raw_type, looked_name = _resolve_group_type(
                        runner,
                        profile=profile,
                        conversation_id=cid,
                        cached_types=conv_types,
                        request_interval=request_interval,
                        sleep_fn=sleep_fn,
                    )
                    if looked_name and not conv_names.get(cid):
                        conv_names[cid] = looked_name
                if not _is_group_type(raw_type):
                    dm_skipped_count += 1
                    continue
                conv_types[cid] = raw_type

                cname = str(
                    item.get("conversationName")
                    or item.get("conversationTitle")
                    or item.get("groupName")
                    or item.get("chatName")
                    or item.get("title")
                    or conv_names.get(cid)
                    or cid[-8:]
                ).strip()
                if sensitive:
                    cname, _ = redact_sensitive_text(cname)
                conv_names[cid] = cname
                if cid not in conv_slugs:
                    conv_slugs[cid] = _sanitize_segment(cname, fallback=cid[-8:], max_len=24)

                sent_ms = _parse_ts_ms(
                    item.get("sentAt")
                    or item.get("sendTime")
                    or item.get("createTime")
                    or item.get("timestamp")
                    or item.get("createdAt")
                    or item.get("msgTime")
                )
                if sent_ms <= 0:
                    sent_ms = now_ms
                win_max_sent_ms = max(win_max_sent_ms, sent_ms)

                recalled = _is_recalled_msg(item)
                sender = apply_secret_scrub(_extract_sender(item))
                body = apply_secret_scrub(_extract_body(item))
                reply_quote = apply_secret_scrub(_extract_reply_quote(item))
                msg_type = str(item.get("msgType") or item.get("messageType") or "").strip().lower()
                raw_mid = str(
                    item.get("msgId") or item.get("messageId") or item.get("msg_id") or item.get("id") or ""
                ).strip()
                if not raw_mid:
                    raw_mid = hashlib.sha256(f"{cid}|{sent_ms}|{sender}|{body[:64]}".encode("utf-8")).hexdigest()[:16]

                if (cid, raw_mid) in seen_batch_keys:
                    continue
                seen_batch_keys.add((cid, raw_mid))

                date_str = _ms_to_dt(sent_ms).strftime("%Y-%m-%d")
                day_redactions = 0
                if sensitive:
                    sender, n_s = redact_sensitive_text(sender)
                    body, n_b = redact_sensitive_text(body)
                    reply_quote, n_q = redact_sensitive_text(reply_quote)
                    day_redactions = n_s + n_b + n_q
                    if day_redactions:
                        total_redactions_by_day[(cid, date_str)] += day_redactions

                if _is_noise_message({"recalled": recalled, "body": body, "msg_type": msg_type}):
                    continue

                if recalled:
                    body = ""
                    reply_quote = ""

                c_hash = _msg_content_hash(recalled=recalled, sender=sender, body=body, reply_quote=reply_quote)
                raw_ev = item.get("editVersion")
                if raw_ev is None:
                    raw_ev = item.get("edit_version")
                if raw_ev is None:
                    raw_ev = item.get("revision")

                prev_row = con.execute(
                    "SELECT edit_version, recalled, content_hash, sent_ms FROM messages WHERE conversation_id = ? AND msg_id = ?",
                    (cid, raw_mid),
                ).fetchone()

                if prev_row is not None:
                    prev_ev, prev_rec, prev_hash, prev_sent_ms = int(prev_row[0]), int(prev_row[1]), str(prev_row[2]), int(prev_row[3])
                    if not force and prev_hash == c_hash and prev_rec == (1 if recalled else 0):
                        skipped_count += 1
                        continue
                    if raw_ev is not None:
                        try:
                            new_ev = max(prev_ev, int(raw_ev))
                        except (TypeError, ValueError):
                            new_ev = prev_ev + 1
                    else:
                        new_ev = prev_ev + 1
                    prev_date = _ms_to_dt(prev_sent_ms).strftime("%Y-%m-%d")
                    dirty_days.add((cid, prev_date))
                    dirty_days.add((cid, date_str))
                else:
                    if raw_ev is not None:
                        try:
                            new_ev = max(0, int(raw_ev))
                        except (TypeError, ValueError):
                            new_ev = 0
                    else:
                        new_ev = 0
                    dirty_days.add((cid, date_str))

                con.execute(
                    """
                    INSERT INTO messages (
                        conversation_id, msg_id, shard_rel, section_key, edit_version,
                        recalled, content_hash, sent_ms, sender, body, reply_quote
                    ) VALUES (?, ?, '', '', ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(conversation_id, msg_id) DO UPDATE SET
                        edit_version = excluded.edit_version,
                        recalled = excluded.recalled,
                        content_hash = excluded.content_hash,
                        sent_ms = excluded.sent_ms,
                        sender = excluded.sender,
                        body = excluded.body,
                        reply_quote = excluded.reply_quote
                    """,
                    (cid, raw_mid, new_ev, 1 if recalled else 0, c_hash, sent_ms, sender, body, reply_quote),
                )
                con.execute(
                    """
                    INSERT INTO conversations (conversation_id, name, slug, conversation_type, member_count, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(conversation_id) DO UPDATE SET
                        name = excluded.name,
                        slug = excluded.slug,
                        conversation_type = excluded.conversation_type,
                        updated_at = excluded.updated_at
                    """,
                    (cid, cname, conv_slugs[cid], raw_type, 0, iso_shanghai(now_dt)),
                )
                synced_count += 1

            if not _check_redaction_epoch(vdir, expected_redaction_epoch):
                con.rollback()
                return False, win_max_sent_ms, win_shards_written

            for cid, date_str in sorted(dirty_days):
                if not _check_redaction_epoch(vdir, expected_redaction_epoch):
                    con.rollback()
                    return False, win_max_sent_ms, win_shards_written
                day_start_dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SHANGHAI_TZ)
                day_start_ms = int(day_start_dt.timestamp() * 1000.0)
                day_end_ms = int((day_start_dt + timedelta(days=1)).timestamp() * 1000.0)
                rows = con.execute(
                    """
                    SELECT msg_id, sent_ms, sender, body, reply_quote, recalled, shard_rel
                    FROM messages
                    WHERE conversation_id = ? AND sent_ms >= ? AND sent_ms < ?
                    ORDER BY sent_ms ASC, msg_id ASC
                    """,
                    (cid, day_start_ms, day_end_ms),
                ).fetchall()
                if not rows:
                    continue

                old_shards = {str(r[6]) for r in rows if r[6]}
                day_msgs: list[dict[str, Any]] = []
                msg_by_id: dict[str, dict[str, Any]] = {}
                for r in rows:
                    mdict = {
                        "msg_id": str(r[0]),
                        "sent_ms": int(r[1]),
                        "sender": str(r[2]),
                        "body": str(r[3]),
                        "reply_quote": str(r[4]),
                        "recalled": bool(r[5]),
                    }
                    day_msgs.append(mdict)
                    msg_by_id[mdict["msg_id"]] = mdict

                g_name = conv_names.get(cid) or cid[-8:]
                g_slug = conv_slugs.get(cid) or _sanitize_segment(g_name, fallback=cid[-8:], max_len=24)
                blocks = _build_topic_blocks(day_msgs)
                prior_redactions = 0
                if sensitive:
                    for old_rel in old_shards:
                        old_p = sources_root / old_rel
                        if old_p.is_file() and not old_p.is_symlink():
                            try:
                                m_rc = _INNER_REDACTION_COUNT_RE.search(old_p.read_text(encoding="utf-8", errors="replace")[:512])
                                if m_rc:
                                    prior_redactions = max(prior_redactions, int(m_rc.group(1)))
                            except OSError:
                                pass
                red_cnt = prior_redactions + total_redactions_by_day.get((cid, date_str), 0)

                shards = _partition_blocks_into_shards(
                    conversation_id=cid,
                    group_name=g_name,
                    date_str=date_str,
                    blocks=blocks,
                    msg_by_id=msg_by_id,
                    redaction_count=red_cnt,
                )
                ym = date_str[:7]
                new_rels: set[str] = set()
                for shard_num, shard_md, shard_blocks in shards:
                    rel_p = f"groups/{g_slug}/{ym}/{date_str}_{g_slug}_p{shard_num:02d}.md"
                    new_rels.add(rel_p)
                    if not _check_redaction_epoch(vdir, expected_redaction_epoch):
                        con.rollback()
                        return False, win_max_sent_ms, win_shards_written
                    atomic_write_text(sources_root / rel_p, shard_md)
                    win_shards_written += 1
                    shards_written += 1
                    for blk in shard_blocks:
                        sec_key = blk["section_key"]
                        for mid in blk["msg_ids"]:
                            con.execute(
                                "UPDATE messages SET shard_rel = ?, section_key = ? WHERE conversation_id = ? AND msg_id = ?",
                                (rel_p, sec_key, cid, mid),
                            )

                for stale_rel in old_shards - new_rels:
                    stale_raw = sources_root / stale_rel
                    try:
                        if not stale_raw.is_symlink():
                            stale_res = stale_raw.resolve()
                            stale_res.relative_to(sources_resolved)
                            if stale_res.is_file():
                                stale_res.unlink(missing_ok=True)
                    except (ValueError, OSError):
                        pass

            return True, win_max_sent_ms, win_shards_written

        for win_idx, (w_start_ms, w_end_ms) in enumerate(windows):
            if not _check_redaction_epoch(vdir, expected_redaction_epoch):
                return _aborted_epoch_report("dingtalk_chat", scope_key, expected_epoch=int(expected_redaction_epoch or 0))

            w_start_iso = start_iso if win_idx == 0 else iso_shanghai(_ms_to_dt(w_start_ms))
            w_end_iso = end_iso if win_idx == len(windows) - 1 else iso_shanghai(_ms_to_dt(w_end_ms))
            w_label = f"{_ms_to_dt(w_start_ms).strftime('%m-%d')}~{_ms_to_dt(w_end_ms).strftime('%m-%d')}"

            win_raw: list[dict[str, Any]] = []
            win_complete = False
            win_errors: list[dict[str, str]] = []

            if scope_mode == "allowlist" and not allow_ids:
                win_complete = True
            elif per_group_latched:
                win_raw, win_complete, win_errors, fb_abort = _run_per_group_fallback(
                    w_start_iso, w_end_iso, win_idx, w_label
                )
                if fb_abort:
                    abort_remaining_windows = True
            else:
                la_partial: list[dict[str, Any]] = []

                def _on_la_page(page_num: int, item_cnt: int, _wl: str = w_label, _wi: int = win_idx) -> None:
                    _emit({
                        "phase": "listing",
                        "done": _wi,
                        "total": len(windows),
                        "synced": synced_count,
                        "current": f"{_wl} 第{page_num}页（本窗 {item_cnt} 条）",
                    })

                try:
                    _la_msgs, win_complete = _fetch_messages_list_all(
                        runner,
                        profile=profile,
                        start_iso=w_start_iso,
                        end_iso=w_end_iso,
                        request_interval=request_interval,
                        sleep_fn=sleep_fn,
                        on_page=_on_la_page,
                        partial_out=la_partial,
                    )
                    win_raw = la_partial
                except Exception as exc:
                    if _is_entitlement_error(exc):
                        per_group_latched = True
                        win_raw, win_complete, win_errors, fb_abort = _run_per_group_fallback(
                            w_start_iso, w_end_iso, win_idx, w_label
                        )
                        if fb_abort:
                            abort_remaining_windows = True
                    else:
                        win_raw = la_partial
                        win_complete = False
                        win_errors.append({"conversation_id": scope_key, "error": apply_secret_scrub(str(exc))})
                        if _is_auth_expired_error(exc):
                            abort_remaining_windows = True
                else:
                    if scope_mode == "allowlist" and not win_complete and not win_errors:
                        win_raw, win_complete, win_errors, fb_abort = _run_per_group_fallback(
                            w_start_iso, w_end_iso, win_idx, w_label
                        )
                        if fb_abort:
                            abort_remaining_windows = True

            if not _check_redaction_epoch(vdir, expected_redaction_epoch):
                return _aborted_epoch_report("dingtalk_chat", scope_key, expected_epoch=int(expected_redaction_epoch or 0))

            flushed_ok, win_max_sent_ms, _win_shards = _flush_window_messages(win_raw)
            if not flushed_ok:
                return _aborted_epoch_report("dingtalk_chat", scope_key, expected_epoch=int(expected_redaction_epoch or 0))

            errors.extend(win_errors)
            if not win_complete:
                all_windows_listing_complete = False

            win_clean = win_complete and not win_errors
            if all_prior_windows_clean and win_clean:
                if win_idx < len(windows) - 1:
                    checkpoint_hw = max(checkpoint_hw, win_max_sent_ms, w_end_ms)
                else:
                    checkpoint_hw = max(checkpoint_hw, win_max_sent_ms)
            else:
                all_prior_windows_clean = False

            now_iso = iso_shanghai(now_dt)
            eff_lb = (
                now_sec
                if (did_lookback and win_idx == len(windows) - 1 and all_prior_windows_clean)
                else last_lookback_at
            )
            con.execute(
                """
                INSERT INTO cursors (scope_key, high_water_ms, last_cursor, last_lookback_at, fetch_mode, updated_at)
                VALUES (?, ?, '', ?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    high_water_ms = excluded.high_water_ms,
                    last_lookback_at = excluded.last_lookback_at,
                    fetch_mode = excluded.fetch_mode,
                    updated_at = excluded.updated_at
                """,
                (scope_key, checkpoint_hw, eff_lb, fetch_mode, now_iso),
            )
            con.commit()

            if abort_remaining_windows:
                all_windows_listing_complete = False
                break

        listing_complete = all_windows_listing_complete

    index_report = None
    if not skip_vault_index and shards_written > 0:
        index_report = sync_vault(vdir, config_dir=config_dir, on_progress=on_progress)

    if errors and synced_count == 0 and skipped_count == 0 and not had_prior_synced:
        status = "FAILED"
    elif not listing_complete:
        status = "PARTIAL_STALE"
    elif errors:
        status = "PARTIAL_SAVED"
    else:
        status = "SUCCEEDED"

    return {
        "ok": status == "SUCCEEDED",
        "status": status,
        "source_type": "dingtalk_chat",
        "target_id": scope_key,
        "vault_name": vault_name,
        "fetch_mode": fetch_mode,
        "synced_count": synced_count,
        "skipped_count": skipped_count,
        "dm_skipped_count": dm_skipped_count,
        "shards_written": shards_written,
        "deleted_count": 0,
        "stub_count": 0,
        "pending_count": 0,
        "listing_complete": listing_complete,
        "errors": errors,
        "synced_at": iso_shanghai(now_dt),
        "index_report": index_report,
    }


def _bump_yaml_redaction_count(md_text: str, added: int) -> str:
    if added <= 0 or not (md_text.startswith("---\n") or md_text.startswith("---\r\n")):
        return md_text
    lines = md_text.splitlines(keepends=True)
    end_idx = None
    for idx in range(1, min(len(lines), 16)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return md_text
    header = "".join(lines[: end_idx + 1])
    rest = "".join(lines[end_idx + 1 :])
    if _INNER_REDACTION_COUNT_RE.search(header):
        header = _INNER_REDACTION_COUNT_RE.sub(
            lambda m: f"redaction_count: {int(m.group(1)) + added}",
            header,
            count=1,
        )
    return header + rest


def redact_vault_dingtalk_files(
    vault_dir: Path | str,
    *,
    expected_redaction_epoch: int | None = None,
) -> dict[str, Any]:
    """Re-redact ``sources/groups/**``, ``sources/minutes/**``, and ``.dingtalk_wal.sqlite`` atomically."""
    vdir = Path(vault_dir).expanduser().resolve()
    if not _check_redaction_epoch(vdir, expected_redaction_epoch):
        return {
            "ok": False,
            "aborted": True,
            "reason": "redaction_epoch_changed",
            "files_scanned": 0,
            "files_redacted": 0,
            "wal_rows_redacted": 0,
            "redactions": 0,
        }

    cfg = VaultConfig.load(vdir)
    sources_root = cfg.sources_root
    sources_resolved = sources_root.resolve()
    files_scanned = 0
    files_redacted = 0
    total_redactions = 0

    for sub_name in ("groups", "minutes"):
        sub_dir = sources_root / sub_name
        if not sub_dir.is_dir() or sub_dir.is_symlink():
            continue
        for fp in sorted(sub_dir.rglob("*.md")):
            if fp.is_symlink():
                continue
            try:
                resolved = fp.resolve()
                resolved.relative_to(sources_resolved)
            except (ValueError, OSError):
                continue
            if not resolved.is_file():
                continue
            files_scanned += 1
            try:
                raw = resolved.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            red_text, cnt = redact_sensitive_text(raw)
            if cnt > 0:
                if not _check_redaction_epoch(vdir, expected_redaction_epoch):
                    return {
                        "ok": False,
                        "aborted": True,
                        "reason": "redaction_epoch_changed",
                        "files_scanned": files_scanned,
                        "files_redacted": files_redacted,
                        "wal_rows_redacted": 0,
                        "redactions": total_redactions,
                    }
                updated = _bump_yaml_redaction_count(red_text, cnt)
                atomic_write_text(resolved, updated)
                files_redacted += 1
                total_redactions += cnt

    wal_rows_redacted = 0
    wal_path = vdir / WAL_DB_FILENAME
    if wal_path.is_file() and not wal_path.is_symlink():
        if not _check_redaction_epoch(vdir, expected_redaction_epoch):
            return {
                "ok": False,
                "aborted": True,
                "reason": "redaction_epoch_changed",
                "files_scanned": files_scanned,
                "files_redacted": files_redacted,
                "wal_rows_redacted": 0,
                "redactions": total_redactions,
            }
        with closing(_open_wal_db(wal_path)) as con:
            msg_rows = con.execute(
                "SELECT conversation_id, msg_id, recalled, sender, body, reply_quote FROM messages"
            ).fetchall()
            for cid, mid, recalled, sender, body, reply_quote in msg_rows:
                r_sender, n_s = redact_sensitive_text(str(sender or ""))
                r_body, n_b = redact_sensitive_text(str(body or ""))
                r_quote, n_q = redact_sensitive_text(str(reply_quote or ""))
                added = n_s + n_b + n_q
                if added > 0:
                    new_hash = _msg_content_hash(
                        recalled=bool(recalled),
                        sender=r_sender,
                        body=r_body,
                        reply_quote=r_quote,
                    )
                    con.execute(
                        "UPDATE messages SET sender = ?, body = ?, reply_quote = ?, content_hash = ? "
                        "WHERE conversation_id = ? AND msg_id = ?",
                        (r_sender, r_body, r_quote, new_hash, cid, mid),
                    )
                    wal_rows_redacted += 1
                    total_redactions += added

            conv_rows = con.execute("SELECT conversation_id, name FROM conversations").fetchall()
            for cid, name in conv_rows:
                r_name, n_n = redact_sensitive_text(str(name or ""))
                if n_n > 0:
                    con.execute("UPDATE conversations SET name = ? WHERE conversation_id = ?", (r_name, cid))
                    wal_rows_redacted += 1
                    total_redactions += n_n

            if not _check_redaction_epoch(vdir, expected_redaction_epoch):
                con.rollback()
                return {
                    "ok": False,
                    "aborted": True,
                    "reason": "redaction_epoch_changed",
                    "files_scanned": files_scanned,
                    "files_redacted": files_redacted,
                    "wal_rows_redacted": 0,
                    "redactions": total_redactions,
                }
            con.commit()

    return {
        "ok": True,
        "aborted": False,
        "files_scanned": files_scanned,
        "files_redacted": files_redacted,
        "wal_rows_redacted": wal_rows_redacted,
        "redactions": total_redactions,
    }
