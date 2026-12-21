"""Periodic LLM Digest generator for DingTalk group chats and AI minutes (P2).

Writes physically separated digest pages under `<wiki_dir>/digests/`:
- `<wiki_dir>/digests/groups/<group_slug>/<YYYY-Www>.md` (or `<YYYY-MM>.md` when `period="monthly"`)
- `<wiki_dir>/digests/minutes/<YYYY-MM>.md`

Never mutates `sources/`, skips `status: reviewed` pages, respects `redaction_state` /
`redaction_epoch` and `assert_vault_llm_allowed()`, strips HTML comments, and records
structured `source_anchors` inside `.dingtalk_wal.sqlite` (`digest_runs`).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .compiler import build_http_llm_caller
from .config import VaultConfig, assert_vault_llm_allowed
from .freshness import first_scalar_field, load_indexed_hashes, parse_wiki_frontmatter, split_frontmatter
from .gateway import resolve_vault_llm_egress
from .state_lock import atomic_write_text
from .time_utils import iso_shanghai, today_shanghai

_SHANGHAI_TZ = timezone(timedelta(hours=8))
_VALID_PERIODS = frozenset({"weekly", "monthly"})
_ALLOWED_REDACTION_STATES = frozenset({"idle", "complete"})

_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_OUTER_FENCE_RE = re.compile(r"^```(?:markdown|md)?\s*\n([\s\S]*?)\n```\s*$", re.IGNORECASE)
_MONTH_DIR_RE = re.compile(r"^\d{4}-\d{2}$")
_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_SLUG_BAD_RE = re.compile(r"[^A-Za-z0-9\u4e00-\u9fff_-]+")
_PUNCT_OR_SPACE_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_KEYWORD_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{2,}|[\u4e00-\u9fff]{2,6}")
_NOISE_ACKS = frozenset({
    "ok",
    "okay",
    "k",
    "kk",
    "yes",
    "no",
    "thx",
    "thanks",
    "收到",
    "好的",
    "好",
    "行",
    "嗯",
    "嗯嗯",
    "哦",
    "啊",
    "谢谢",
    "多谢",
    "已读",
    "了解",
    "明白",
    "赞",
    "辛苦",
    "辛苦了",
    "1",
    "+1",
    "666",
    "[表情]",
    "[动画表情]",
    "[图片]",
    "[语音]",
    "[视频]",
    "[文件]",
})
_STOPWORDS = frozenset({
    "我们", "你们", "他们", "这个", "那个", "什么", "怎么", "可以", "需要", "已经",
    "现在", "今天", "明天", "昨天", "一下", "一个", "没有", "不是", "就是", "还是",
    "因为", "所以", "如果", "但是", "然后", "或者", "大家", "收到", "好的", "谢谢",
    "the", "and", "for", "that", "this", "with", "from", "have", "will", "not",
})


def _safe_slug(raw: str, *, fallback: str = "group") -> str:
    cleaned = _SLUG_BAD_RE.sub("-", str(raw or "").strip()).strip("-_.")
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    return cleaned[:48]


def _yaml_quote(value: str) -> str:
    escaped = str(value or "").replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")
    return f'"{escaped}"'


def _strip_html_comments(text: str) -> str:
    return _HTML_COMMENT_RE.sub("", text or "")


def _is_noise_message(body: str, *, recalled: bool = False) -> bool:
    if recalled:
        return True
    s = str(body or "").strip()
    if not s:
        return True
    low = s.lower()
    if "@all" in low or "@所有人" in s:
        return False
    if low in _NOISE_ACKS:
        return True
    if not _PUNCT_OR_SPACE_RE.sub("", s):
        return True
    if len(s) == 1 and s not in {"是", "否"}:
        return True
    return False


def _period_key_from_ms(sent_ms: int, period: str) -> str:
    dt = datetime.fromtimestamp(max(0, int(sent_ms)) / 1000.0, tz=_SHANGHAI_TZ)
    if period == "monthly":
        return dt.strftime("%Y-%m")
    iso_y, iso_w, _ = dt.isocalendar()
    return f"{iso_y:04d}-W{iso_w:02d}"


def _period_key_from_date_str(date_str: str, period: str) -> str:
    m = _DATE_PREFIX_RE.search(str(date_str or "").strip())
    if not m:
        return ""
    try:
        dt = datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=_SHANGHAI_TZ)
    except ValueError:
        return ""
    if period == "monthly":
        return dt.strftime("%Y-%m")
    iso_y, iso_w, _ = dt.isocalendar()
    return f"{iso_y:04d}-W{iso_w:02d}"


def _month_key_from_path_or_fm(md_path: Path, sources_root: Path, fm: str) -> str:
    try:
        rel = md_path.relative_to(sources_root)
        for part in rel.parts[:-1]:
            if _MONTH_DIR_RE.match(part):
                return part
    except ValueError:
        pass
    m_fn = _DATE_PREFIX_RE.search(md_path.name)
    if m_fn:
        return m_fn.group(1)[:7]
    src_mtime = first_scalar_field(fm, ("source_mtime", "updated", "date"))
    m_fm = _DATE_PREFIX_RE.search(src_mtime)
    if m_fm:
        return m_fm.group(1)[:7]
    return today_shanghai()[:7]


def _iter_safe_md_files(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    root_resolved = root.resolve()
    out: list[Path] = []
    for p in root.rglob("*.md"):
        try:
            rel = p.relative_to(root)
        except ValueError:
            continue
        if any(part.startswith(".") for part in rel.parts):
            continue
        cur = root
        symlinked = False
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                symlinked = True
                break
        if symlinked or not p.is_file():
            continue
        if root_resolved not in p.resolve().parents:
            continue
        out.append(p)
    return sorted(out, key=lambda x: x.relative_to(root).as_posix())


def _extract_keywords(texts: list[str], *, limit: int = 4) -> list[str]:
    counts: Counter[str] = Counter()
    for t in texts:
        for m in _KEYWORD_TOKEN_RE.findall(t or ""):
            low = m.lower()
            if low in _STOPWORDS or m in _STOPWORDS:
                continue
            counts[m] += 1
    return [tok for tok, _ in counts.most_common(limit)]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_reviewed_page(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    fm, _ = split_frontmatter(raw)
    status = str(parse_wiki_frontmatter(fm).get("status") or "").strip().lower()
    return status == "reviewed"


def _clean_llm_digest_body(raw_reply: str) -> str:
    text = str(raw_reply or "").strip()
    m_fence = _OUTER_FENCE_RE.match(text)
    if m_fence:
        text = m_fence.group(1).strip()
    if text.startswith("---\n") or text.startswith("---\r\n"):
        _, body = split_frontmatter(text)
        text = body.strip()
    # Drop duplicate top-level H1 if the model emitted one (we render canonical H1)
    lines = text.splitlines()
    if lines and lines[0].lstrip().startswith("# ") and not lines[0].lstrip().startswith("## "):
        lines = lines[1:]
        while lines and not lines[0].strip():
            lines = lines[1:]
    text = "\n".join(lines).strip()
    text = _strip_html_comments(text).strip()
    return text


def _open_wal(wal_path: Path) -> sqlite3.Connection:
    wal_path.parent.mkdir(parents=True, exist_ok=True)
    created = not wal_path.exists()
    conn = sqlite3.connect(str(wal_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS digest_runs (
            run_id TEXT PRIMARY KEY,
            digest_rel TEXT NOT NULL,
            scope_type TEXT NOT NULL,
            scope_key TEXT NOT NULL,
            period_key TEXT NOT NULL,
            status TEXT NOT NULL,
            source_count INTEGER NOT NULL,
            source_anchors_json TEXT NOT NULL,
            redacted_epoch INTEGER NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    if created and os.name != "nt":
        try:
            os.chmod(wal_path, 0o600)
        except OSError:
            pass
    return conn


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _collect_group_buckets_from_wal(
    cfg: VaultConfig,
    wal_path: Path,
    *,
    period: str,
) -> dict[tuple[str, str], dict[str, Any]]:
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    if not wal_path.is_file():
        return buckets
    conn = sqlite3.connect(str(wal_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        if not _table_exists(conn, "messages"):
            return buckets
        conv_names: dict[str, str] = {}
        if _table_exists(conn, "conversations"):
            try:
                cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(conversations)").fetchall()}
                name_col = "name" if "name" in cols else ("slug" if "slug" in cols else "")
                if name_col and "conversation_id" in cols:
                    for r in conn.execute(f"SELECT conversation_id, {name_col} FROM conversations").fetchall():
                        conv_names[str(r[0])] = str(r[1] or r[0])
            except sqlite3.Error:
                conv_names = {}
        rows = conn.execute(
            """
            SELECT conversation_id, msg_id, shard_rel, section_key, recalled, sent_ms, sender, body
            FROM messages
            ORDER BY sent_ms ASC, msg_id ASC
            """
        ).fetchall()
    finally:
        conn.close()

    for r in rows:
        body = str(r["body"] or "")
        recalled = bool(r["recalled"])
        if _is_noise_message(body, recalled=recalled):
            continue
        cid = str(r["conversation_id"] or "")
        shard_rel = str(r["shard_rel"] or "").replace("\\", "/").lstrip("/")
        # Prefer shard directory slug when present so digest path aligns with sources/groups/<slug>/
        group_slug = ""
        parts = shard_rel.split("/")
        if len(parts) >= 2 and parts[0] == "groups":
            group_slug = _safe_slug(parts[1], fallback="group")
        conv_name = conv_names.get(cid) or group_slug or cid or "group"
        if not group_slug:
            group_slug = _safe_slug(conv_name, fallback=_safe_slug(cid, fallback="group"))
        period_key = _period_key_from_ms(int(r["sent_ms"] or 0), period)
        key = (group_slug, period_key)
        b = buckets.setdefault(
            key,
            {
                "group_slug": group_slug,
                "group_name": conv_name,
                "period_key": period_key,
                "conversation_id": cid,
                "messages": [],
                "sources": [],
                "anchors": [],
            },
        )
        sender = str(r["sender"] or "").strip() or "未知"
        b["messages"].append({"sender": sender, "body": body.strip(), "sent_ms": int(r["sent_ms"] or 0)})
        if shard_rel:
            src_ref = cfg.normalize_source_ref(shard_rel)
            if src_ref not in b["sources"]:
                b["sources"].append(src_ref)
        b["anchors"].append({
            "conversation_id": cid,
            "msg_id": str(r["msg_id"] or ""),
            "shard_rel": shard_rel,
            "section_key": str(r["section_key"] or ""),
        })
    return buckets


def _collect_group_buckets_from_sources(
    cfg: VaultConfig,
    *,
    period: str,
) -> dict[tuple[str, str], dict[str, Any]]:
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    groups_dir = cfg.sources_root / "groups"
    for md_path in _iter_safe_md_files(groups_dir):
        rel = md_path.relative_to(cfg.sources_root).as_posix()
        rel_parts = md_path.relative_to(groups_dir).parts
        if len(rel_parts) < 2:
            continue
        group_slug = _safe_slug(rel_parts[0], fallback="group")
        raw = md_path.read_text(encoding="utf-8", errors="replace")
        fm, body = split_frontmatter(raw)
        cid = first_scalar_field(fm, ("conversation_id",))
        p_key = _period_key_from_date_str(md_path.name, period)
        if not p_key:
            p_key = _period_key_from_date_str(first_scalar_field(fm, ("source_mtime",)), period)
        if not p_key:
            p_key = today_shanghai()[:7] if period == "monthly" else _period_key_from_date_str(today_shanghai(), "weekly")
        # Extract non-empty non-header lines as approximate messages for fallback vaults without WAL
        msg_lines: list[dict[str, Any]] = []
        for ln in body.splitlines():
            s = ln.strip()
            if not s or s.startswith("#") or s.startswith("- 来源:") or s.startswith("- 日期:") or s.startswith("- 作者:") or s.startswith("- 编号:"):
                continue
            if _is_noise_message(s):
                continue
            msg_lines.append({"sender": "", "body": s, "sent_ms": 0})
        key = (group_slug, p_key)
        b = buckets.setdefault(
            key,
            {
                "group_slug": group_slug,
                "group_name": group_slug,
                "period_key": p_key,
                "conversation_id": cid,
                "messages": [],
                "sources": [],
                "anchors": [],
            },
        )
        b["messages"].extend(msg_lines)
        src_ref = cfg.normalize_source_ref(rel)
        if src_ref not in b["sources"]:
            b["sources"].append(src_ref)
        b["anchors"].append({
            "conversation_id": cid,
            "shard_rel": rel,
            "section_key": "",
        })
    return buckets


def _collect_minutes_buckets(cfg: VaultConfig) -> dict[str, dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    minutes_dir = cfg.sources_root / "minutes"
    for md_path in _iter_safe_md_files(minutes_dir):
        rel = md_path.relative_to(cfg.sources_root).as_posix()
        raw = md_path.read_text(encoding="utf-8", errors="replace")
        fm, body = split_frontmatter(raw)
        month_key = _month_key_from_path_or_fm(md_path, cfg.sources_root, fm)
        task_uuid = first_scalar_field(fm, ("task_uuid",))
        src_mtime = first_scalar_field(fm, ("source_mtime",))
        src_ref = cfg.normalize_source_ref(rel)
        b = buckets.setdefault(
            month_key,
            {
                "month_key": month_key,
                "items": [],
                "sources": [],
                "anchors": [],
            },
        )
        b["items"].append({
            "rel": rel,
            "title": md_path.stem,
            "body": _strip_html_comments(body)[:4000],
        })
        if src_ref not in b["sources"]:
            b["sources"].append(src_ref)
        b["anchors"].append({
            "source_rel": rel,
            "task_uuid": task_uuid,
            "source_mtime": src_mtime,
        })
    return buckets


def _build_digest_frontmatter(
    *,
    title: str,
    digest_period: str,
    redacted_epoch: int,
    sources: list[str],
    source_hashes: dict[str, str],
) -> str:
    lines = [
        "---",
        f"title: {_yaml_quote(title)}",
        "type: digest",
        "status: draft",
        f"updated: {today_shanghai()}",
        f"digest_period: {_yaml_quote(digest_period)}",
        "digest_version: 1",
        f"redacted_epoch: {int(redacted_epoch)}",
        "sources:",
    ]
    for s in sources:
        lines.append(f"  - {_yaml_quote(s)}")
    if source_hashes:
        lines.append("source_hashes:")
        for s_ref, sh in source_hashes.items():
            lines.append(f"  {_yaml_quote(s_ref)}: {_yaml_quote(sh)}")
    else:
        lines.append("source_hashes: {}")
    lines.append("---")
    return "\n".join(lines)


def _compute_source_hashes(cfg: VaultConfig, sources: list[str], indexed_hashes: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for src_ref in sources:
        norm = cfg.normalize_source_ref(src_ref)
        sh = indexed_hashes.get(norm)
        if not sh:
            resolved = cfg.resolve_source_file(norm)
            if resolved is not None and resolved[0].is_file():
                try:
                    sh = _sha256_file(resolved[0])
                except OSError:
                    sh = ""
        if sh:
            out[norm] = sh
    return out


def generate_dingtalk_digests(
    vault_dir: Path | str,
    *,
    llm_fn: Callable[[str, str], str] | None = None,
    base_url: str = "",
    period: str = "weekly",
    min_messages: int = 5,
    config_dir: Path | str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Generate isolated periodic LLM digests under `<wiki_dir>/digests/`."""
    eff_period = str(period or "weekly").strip().lower()
    if eff_period not in _VALID_PERIODS:
        raise ValueError(f"Unsupported digest period '{period}'; expected 'weekly' or 'monthly'")
    eff_min_messages = max(1, int(min_messages))

    cfg = VaultConfig.load(vault_dir)
    if cfg.redaction_state not in _ALLOWED_REDACTION_STATES:
        raise PermissionError(
            f"REDACTION_IN_PROGRESS: Vault '{cfg.name}' redaction_state='{cfg.redaction_state}' blocks digest generation."
        )
    start_epoch = int(cfg.redaction_epoch)
    eff_base = str(base_url or os.environ.get("WCTX_BASE_URL") or "").strip()

    if not dry_run:
        eff_egress = resolve_vault_llm_egress(cfg.llm_egress, vault_sensitive=bool(cfg.sensitive))
        if eff_egress == "forbid" or llm_fn is None:
            assert_vault_llm_allowed(cfg, eff_base, config_dir=config_dir)
        elif eff_base:
            assert_vault_llm_allowed(cfg, eff_base, config_dir=config_dir)

    wal_path = cfg.root / ".dingtalk_wal.sqlite"
    indexed_hashes = load_indexed_hashes(cfg)

    group_buckets = _collect_group_buckets_from_wal(cfg, wal_path, period=eff_period)
    if not group_buckets:
        group_buckets = _collect_group_buckets_from_sources(cfg, period=eff_period)
    minutes_buckets = _collect_minutes_buckets(cfg)

    planned: list[dict[str, Any]] = []
    skipped_reviewed: list[str] = []
    skipped_groups: list[dict[str, Any]] = []

    for (_slug, p_key), b in sorted(group_buckets.items()):
        msg_cnt = len(b["messages"])
        if msg_cnt < eff_min_messages:
            skipped_groups.append({
                "group_slug": b["group_slug"],
                "period_key": p_key,
                "message_count": msg_cnt,
                "reason": "below_min_messages",
            })
            continue
        rel_wiki = f"digests/groups/{b['group_slug']}/{p_key}.md"
        dest = cfg.wiki_root / rel_wiki
        if _is_reviewed_page(dest):
            skipped_reviewed.append(rel_wiki)
            continue
        planned.append({
            "scope_type": "group",
            "scope_key": b["group_slug"],
            "display_name": b["group_name"],
            "period_key": p_key,
            "rel_wiki": rel_wiki,
            "dest": dest,
            "bucket": b,
        })

    for month_key, b in sorted(minutes_buckets.items()):
        if not b["items"]:
            continue
        rel_wiki = f"digests/minutes/{month_key}.md"
        dest = cfg.wiki_root / rel_wiki
        if _is_reviewed_page(dest):
            skipped_reviewed.append(rel_wiki)
            continue
        planned.append({
            "scope_type": "minutes",
            "scope_key": "minutes",
            "display_name": "AI 听记",
            "period_key": month_key,
            "rel_wiki": rel_wiki,
            "dest": dest,
            "bucket": b,
        })

    if dry_run:
        return {
            "ok": True,
            "vault": cfg.name,
            "period": eff_period,
            "dry_run": True,
            "generated_pages": [],
            "skipped_reviewed_pages": skipped_reviewed,
            "skipped_groups": skipped_groups,
            "planned_pages": [p["rel_wiki"] for p in planned],
            "digest_runs": [],
        }

    caller = llm_fn or build_http_llm_caller(base_url=eff_base or None)
    generated_pages: list[str] = []
    digest_runs: list[dict[str, Any]] = []

    def _check_epoch_still_valid() -> None:
        cur_cfg = VaultConfig.load(cfg.root)
        if int(cur_cfg.redaction_epoch) != start_epoch or cur_cfg.redaction_state not in _ALLOWED_REDACTION_STATES:
            raise PermissionError(
                f"REDACTION_EPOCH_CHANGED: Vault '{cfg.name}' epoch changed "
                f"({start_epoch} -> {cur_cfg.redaction_epoch}, state='{cur_cfg.redaction_state}'); aborting digest write."
            )

    sys_prompt = (
        "You are a concise technical librarian synthesizing DingTalk records into a structured Markdown digest.\n"
        "Rules:\n"
        "1. Output ONLY Markdown body sections starting with `##` / `###` (no YAML frontmatter, no H1, no outer code fences).\n"
        "2. Do NOT emit any HTML comments (`<!-- ... -->`).\n"
        "3. Preserve exact numbers, versions, dates, owners, decisions, and action items. Never fabricate facts.\n"
    )

    wal_conn: sqlite3.Connection | None = None
    try:
        for item in planned:
            _check_epoch_still_valid()
            b = item["bucket"]
            p_key = item["period_key"]
            rel_wiki = item["rel_wiki"]
            dest: Path = item["dest"]
            sources: list[str] = list(b["sources"])
            src_hashes = _compute_source_hashes(cfg, sources, indexed_hashes)

            if item["scope_type"] == "group":
                gname = str(item["display_name"])
                msg_texts = [m["body"] for m in b["messages"]]
                kws = _extract_keywords(msg_texts, limit=4)
                kw_suffix = f"：{'、'.join(kws)}" if kws else ""
                title = f"{p_key} {gname} 群聊周期摘要"
                user_prompt = json.dumps(
                    {
                        "type": "dingtalk_group_digest",
                        "period": p_key,
                        "group": gname,
                        "keywords": kws,
                        "message_count": len(b["messages"]),
                        "messages": b["messages"][:200],
                    },
                    ensure_ascii=False,
                )
                body_gen = _clean_llm_digest_body(caller(sys_prompt, user_prompt))
                if not body_gen:
                    body_gen = f"## {p_key} {gname} 讨论要点\n\n本期共筛选 {len(b['messages'])} 条有效消息。"
                heading_block = f"# {title}\n\n## {p_key} {gname} 核心摘要{kw_suffix}\n\n{body_gen}"
                source_list_md = "\n".join(f"- `{s}`" for s in sources)
                full_md = (
                    _build_digest_frontmatter(
                        title=title,
                        digest_period=p_key,
                        redacted_epoch=start_epoch,
                        sources=sources,
                        source_hashes=src_hashes,
                    )
                    + "\n\n"
                    + heading_block.strip()
                    + f"\n\n## {p_key} {gname} 溯源分片\n\n{source_list_md}\n"
                )
            else:
                title = f"{p_key} AI 听记月度摘要"
                kws = _extract_keywords([it["title"] + " " + it["body"][:800] for it in b["items"]], limit=4)
                kw_suffix = f"：{'、'.join(kws)}" if kws else ""
                user_prompt = json.dumps(
                    {
                        "type": "dingtalk_minutes_digest",
                        "period": p_key,
                        "meeting_count": len(b["items"]),
                        "keywords": kws,
                        "meetings": b["items"][:50],
                    },
                    ensure_ascii=False,
                )
                body_gen = _clean_llm_digest_body(caller(sys_prompt, user_prompt))
                if not body_gen:
                    body_gen = f"## {p_key} AI 听记汇总\n\n本月共汇总 {len(b['items'])} 场会议纪要。"
                heading_block = f"# {title}\n\n## {p_key} 会议纪要与行动项汇总{kw_suffix}\n\n{body_gen}"
                source_list_md = "\n".join(f"- `{s}`" for s in sources)
                full_md = (
                    _build_digest_frontmatter(
                        title=title,
                        digest_period=p_key,
                        redacted_epoch=start_epoch,
                        sources=sources,
                        source_hashes=src_hashes,
                    )
                    + "\n\n"
                    + heading_block.strip()
                    + f"\n\n## {p_key} AI 听记溯源清单\n\n{source_list_md}\n"
                )

            # Final hard invariant: zero HTML comments anywhere in generated digest Markdown
            full_md = _strip_html_comments(full_md)
            _check_epoch_still_valid()
            atomic_write_text(dest, full_md)
            generated_pages.append(rel_wiki)

            if wal_conn is None:
                wal_conn = _open_wal(wal_path)
            run_id = f"dg_{uuid.uuid4().hex[:12]}"
            created_at = iso_shanghai()
            anchors = list(b["anchors"])
            wal_conn.execute(
                """
                INSERT INTO digest_runs (
                    run_id, digest_rel, scope_type, scope_key, period_key,
                    status, source_count, source_anchors_json, redacted_epoch, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    rel_wiki,
                    item["scope_type"],
                    item["scope_key"],
                    p_key,
                    "done",
                    len(sources),
                    json.dumps(anchors, ensure_ascii=False),
                    start_epoch,
                    created_at,
                ),
            )
            wal_conn.commit()
            digest_runs.append({
                "run_id": run_id,
                "digest_rel": rel_wiki,
                "scope_type": item["scope_type"],
                "scope_key": item["scope_key"],
                "period_key": p_key,
                "source_count": len(sources),
                "anchor_count": len(anchors),
            })
    finally:
        if wal_conn is not None:
            wal_conn.close()

    return {
        "ok": True,
        "vault": cfg.name,
        "period": eff_period,
        "dry_run": False,
        "generated_pages": generated_pages,
        "skipped_reviewed_pages": skipped_reviewed,
        "skipped_groups": skipped_groups,
        "planned_pages": [p["rel_wiki"] for p in planned],
        "digest_runs": digest_runs,
    }
