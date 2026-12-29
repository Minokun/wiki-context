"""Controllable, non-intrusive Agent Memory Harvester (`M1` for `v0.5.21`).

Design constraints (hardened by 6-round adversarial review):
- Supported channels ONLY: Claude Code (`PreCompact`/`SessionEnd` hook + JSONL transcripts),
  Codex (`~/.codex/sessions/*.jsonl`), and Git commit messages.
- Explicitly NOT supported here: Antigravity (`agy`) has no `PreCompact`/`SessionEnd` contract,
  and Cursor `state.vscdb` collection is deferred to `v0.5.23+`.
- Strict anti-echo loop guard: drops all `tool_result`, `tool_use`, `system`, MCP outputs,
  `<system-reminder>`, `<SYSTEM_MESSAGE>`, and `<wiki_context>` blocks before extraction.
- Physical quarantine: by default (`WCTX_MEMORY_INBOX_ONLY=1`), or for any Core kind
  (`profile`/`preference`/`rule`) / heuristic fallback, writes go ONLY to `.inbox/*.md`
  with `trust_tier=0`, honoring `.inbox/rejected.jsonl` 30-day SHA-256 deduplication.
- Instant rollback switches: `WCTX_MEMORY_HARVEST=0` and `WCTX_MEMORY_INBOX_ONLY=1`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Sequence

from .compiler import LLMCallable, build_http_llm_caller
from .memory import (
    CORE_MEMORY_KINDS,
    TRUST_TIER_OBSERVED,
    VALID_MEMORY_KINDS,
    MemoryEngine,
    _clean_str_list,
    is_incognito_active,
    is_project_private,
    resolve_project_key,
)
from .memory_dream import _extract_json_object, resolve_console_llm_params
from .memory_mcp import resolve_config_dir
from .state_lock import atomic_write_text, file_lock
from .telemetry import apply_secret_scrub

_DROP_BLOCK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"<system-reminder>[\s\S]*?</system-reminder>", re.I),
    re.compile(r"<SYSTEM_MESSAGE>[\s\S]*?</SYSTEM_MESSAGE>", re.I),
    re.compile(r"<wiki_context\b[^>]*>[\s\S]*?</wiki_context>", re.I),
    re.compile(r"#\s*AGENTS\.md instructions[^\n]*\n[\s\S]*?</INSTRUCTIONS>", re.I),
    re.compile(r"<INSTRUCTIONS\b[^>]*>[\s\S]*?</INSTRUCTIONS>", re.I),
    re.compile(r"<user_instructions\b[^>]*>[\s\S]*?</user_instructions>", re.I),
    re.compile(r"<environment_context\b[^>]*>[\s\S]*?</environment_context>", re.I),
    re.compile(r"<in-app-browser-context\b[^>]*>[\s\S]*?</in-app-browser-context>", re.I),
    re.compile(r"<turn_aborted\b[^>]*>[\s\S]*?</turn_aborted>", re.I),
    re.compile(r"<task-notification\b[^>]*>[\s\S]*?</task-notification>", re.I),
    re.compile(r"<subagent_notification\b[^>]*>[\s\S]*?</subagent_notification>", re.I),
    re.compile(r"<local-command-caveat\b[^>]*>[\s\S]*?</local-command-caveat>", re.I),
    re.compile(r"<local-command-stdout\b[^>]*>[\s\S]*?</local-command-stdout>", re.I),
    re.compile(r"<command-name\b[^>]*>[\s\S]*?</command-name>", re.I),
    re.compile(r"<command-message\b[^>]*>[\s\S]*?</command-message>", re.I),
    re.compile(r"<command-args\b[^>]*>[\s\S]*?</command-args>", re.I),
    re.compile(r"<!--\s*>>>\s*wiki-context managed\s*>>>\s*-->[\s\S]*?<!--\s*<<<\s*wiki-context managed\s*<<<\s*-->", re.I),
    re.compile(r"<image\b[^>]*>|</image>", re.I),
)

_CODEX_AMBIENT_PREAMBLE_RE = re.compile(
    r"^\s*(?:#\s*(?:Files mentioned by the user|Chrome tabs):[\s\S]*?)##\s*My request(?:\s+for\s+Codex)?:\s*",
    re.I,
)
_STANDALONE_AGENTS_HEADER_RE = re.compile(r"^\s*#\s*AGENTS\.md instructions\b", re.I)
_IN_APP_BROWSER_CTX_RE = re.compile(r"<in-app-browser-context\b", re.I)
_LEADING_USER_REQUEST_RE = re.compile(r"^\s*(?:##\s*My request(?:\s+for\s+Codex)?|User request):\s*", re.I)

_IGNORED_JSONL_ROLES = frozenset({
    "tool",
    "tool_result",
    "tool_use",
    "system",
    "function_call",
    "function_call_output",
    "mcp_tool_result",
})

_SIGNAL_RE = re.compile(
    r"(记住|以后|今后|不要|别再|必须|总是|永远|偏好|习惯|决定|改用|避免|规矩|规范|禁止|不要用|应该用|"
    r"\b(?:remember|always|never|prefer|avoid|must|rule|convention|workflow|decided|instead of|stop using|do not)\b)",
    re.I,
)

_LLM_SIGNAL_EXTRA_RE = re.compile(
    r"(优先|尽量|统一|默认|直接用|改成|换成|改到|选型|配置|方案|架构|策略|规定|约定|契约|要求|不得|应当|上限|红线|口径|"
    r"我们(?:自己|团队|项目|平台)|我(?:使用|用的|喜欢|倾向|关注)|主模型|子代理|部署|回撤|复利)",
    re.I,
)

_NOISE_LINE_RE = re.compile(
    r"^(?:\s*Traceback \(most recent call last\):|\s*File \".*\", line \d+|diff --git |@@ -\d+|\+\+\+ |--- |\s*⏺\s+|\s*(?:Warning|Error|FATAL):\s+)",
    re.I,
)

_TRIVIAL_COMMIT_RE = re.compile(
    r"^(?:wip|typo|typos|fmt|format|lint|bump|merge |revert |chore\(release\)|release\()",
    re.I,
)


def is_harvest_enabled() -> bool:
    return os.environ.get("WCTX_MEMORY_HARVEST", "1").strip().lower() not in {"0", "false", "no", "off"}


def is_inbox_only_mode() -> bool:
    return os.environ.get("WCTX_MEMORY_INBOX_ONLY", "1").strip().lower() not in {"0", "false", "no", "off"}


def is_heuristic_fallback_enabled() -> bool:
    """Disable silent heuristic fallback in LLM mode by default to prevent noisy inbox pollution."""
    return os.environ.get("WCTX_MEMORY_HEURISTIC_FALLBACK", "0").strip().lower() in {"1", "true", "yes", "on"}


def strip_noise_and_echo(text: str) -> str:
    """Strip injected context/tool envelopes and scrub secrets."""
    raw = str(text or "")
    had_browser_ctx = bool(_IN_APP_BROWSER_CTX_RE.search(raw))
    out = raw
    for pat in _DROP_BLOCK_PATTERNS:
        out = pat.sub(" ", out)
    if _STANDALONE_AGENTS_HEADER_RE.match(out):
        return ""
    out = _CODEX_AMBIENT_PREAMBLE_RE.sub("", out)
    if had_browser_ctx or re.match(r"^\s*##\s*My request(?:\s+for\s+Codex)?:\s*", out, re.I):
        out = _LEADING_USER_REQUEST_RE.sub("", out)
    out = re.sub(r"\s+", " ", out).strip()
    return apply_secret_scrub(out)


def _extract_clean_text_from_content(content: Any) -> str:
    """Extract only clean human text from Claude/Codex message content blocks."""
    if isinstance(content, str):
        return strip_noise_and_echo(content)
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                cleaned = strip_noise_and_echo(item)
                if cleaned:
                    parts.append(cleaned)
                continue
            if not isinstance(item, dict):
                continue
            btype = str(item.get("type") or "").strip().lower()
            if btype in _IGNORED_JSONL_ROLES or "tool" in btype:
                continue
            if btype in {"text", "input_text", "user_text", ""}:
                txt = str(item.get("text") or item.get("content") or "")
                cleaned = strip_noise_and_echo(txt)
                if cleaned:
                    parts.append(cleaned)
        return " ".join(parts).strip()
    if isinstance(content, dict):
        btype = str(content.get("type") or "").strip().lower()
        if btype in _IGNORED_JSONL_ROLES or "tool" in btype:
            return ""
        return _extract_clean_text_from_content(content.get("text") or content.get("content") or "")
    return ""


def parse_jsonl_utterances(
    jsonl_path: Path,
    *,
    start_offset: int = 0,
    max_bytes: int = 256 * 1024,
) -> tuple[list[str], int]:
    """Read new JSONL lines incrementally from ``start_offset`` and extract clean user utterances."""
    p = Path(jsonl_path)
    if not p.is_file():
        return [], start_offset
    size = p.stat().st_size
    offset = 0 if start_offset < 0 or start_offset > size else start_offset
    if offset == size:
        return [], size

    with p.open("rb") as fh:
        fh.seek(offset)
        raw_chunk = fh.read(max_bytes)

    # Trim at last complete newline so partial lines wait for next tick
    nl_pos = raw_chunk.rfind(b"\n")
    if nl_pos == -1:
        if offset + len(raw_chunk) < size:
            return [], offset
        line_bytes = raw_chunk
        new_offset = offset + len(raw_chunk)
    else:
        line_bytes = raw_chunk[:nl_pos + 1]
        new_offset = offset + len(line_bytes)

    utterances: list[str] = []
    for raw_ln in line_bytes.decode("utf-8", errors="replace").splitlines():
        s = raw_ln.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue

        rtype = str(rec.get("type") or "").strip().lower()
        if rtype in _IGNORED_JSONL_ROLES:
            continue
        # Codex envelope: {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [...]}}
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else None
        if payload is not None:
            ptype = str(payload.get("type") or "").strip().lower()
            prole = str(payload.get("role") or "").strip().lower()
            if ptype in _IGNORED_JSONL_ROLES or "tool" in ptype or prole in _IGNORED_JSONL_ROLES:
                continue
            if prole != "user" and rtype != "user":
                continue
            clean = _extract_clean_text_from_content(payload.get("content") or payload.get("text"))
            if clean:
                utterances.append(clean)
            continue

        # Claude Code JSONL: {"type": "user", "message": {"role": "user", "content": ...}}
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else None
        if msg is not None:
            role = str(msg.get("role") or rtype).strip().lower()
            if role != "user":
                continue
            clean = _extract_clean_text_from_content(msg.get("content"))
            if clean:
                utterances.append(clean)
            continue

        # Flat JSONL format: {"role": "user", "text": "..."}
        role = str(rec.get("role") or rtype).strip().lower()
        if role == "user":
            clean = _extract_clean_text_from_content(rec.get("content") or rec.get("text"))
            if clean:
                utterances.append(clean)

    return utterances, new_offset


def _decompress_zstd_bytes(path: Path) -> bytes:
    """Read raw session bytes, transparently decompressing `.zstd`/`.zst` files."""
    if path.suffix.lower() not in {".zstd", ".zst"}:
        return path.read_bytes()
    raw = path.read_bytes()
    try:
        from compression import zstd as _stdlib_zstd  # Python 3.14+

        return _stdlib_zstd.decompress(raw)
    except ImportError:
        pass
    try:
        import zstandard as _zstd  # type: ignore[import-not-found]

        dctx = _zstd.ZstdDecompressor()
        with dctx.stream_reader(raw) as reader:
            return reader.read()
    except ImportError:
        pass
    zstd_bin = shutil.which("zstd")
    if not zstd_bin:
        raise RuntimeError(f"Cannot decompress zstd session log without zstd support: {path}")
    proc = subprocess.run([zstd_bin, "-d", "-c", str(path)], capture_output=True, timeout=10, check=True)
    return proc.stdout


def parse_dsh_session_utterances(
    session_path: Path,
    *,
    start_line: int = 0,
    max_utterances: int = 200,
) -> tuple[list[str], int, dict[str, Any]]:
    """Decompress and extract clean human utterances from a DSH `session.v*.jsonl.zstd` log."""
    p = Path(session_path)
    meta: dict[str, Any] = {"cwd": "", "session_id": "", "delegation_depth": 0}
    if not p.is_file():
        return [], start_line, meta
    try:
        raw_bytes = _decompress_zstd_bytes(p)
    except Exception:
        return [], start_line, meta

    lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
    if lines:
        try:
            hdr = json.loads(lines[0])
            if isinstance(hdr, dict) and hdr.get("type") == "session":
                meta["cwd"] = str(hdr.get("cwd") or "").strip()
                meta["session_id"] = str(hdr.get("id") or "").strip()
                try:
                    meta["delegation_depth"] = int(hdr.get("delegationDepth") or 0)
                except (TypeError, ValueError):
                    meta["delegation_depth"] = 0
        except ValueError:
            pass

    if int(meta.get("delegation_depth") or 0) > 0:
        return [], len(lines), meta

    eff_start = 0 if start_line < 0 or start_line > len(lines) else start_line
    utterances: list[str] = []
    for raw_ln in lines[eff_start:]:
        s = raw_ln.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("type") != "user/message":
            continue
        data = rec.get("data")
        if not isinstance(data, dict):
            continue
        src = data.get("source")
        if not isinstance(src, dict) or str(src.get("kind") or "").strip().lower() != "user":
            continue
        clean = _extract_clean_text_from_content(data.get("content"))
        if not clean or clean.startswith("Current runtime context."):
            continue
        utterances.append(clean)

    cap = max(1, int(max_utterances))
    return utterances[-cap:], len(lines), meta


def _extract_jsonl_cwd(jsonl_path: Path) -> str:
    """Best-effort extraction of workspace ``cwd`` from the header lines of a JSONL session log."""
    try:
        with jsonl_path.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(5):
                line = fh.readline(65536).strip()
                if not line:
                    continue
                obj = json.loads(line)
                if not isinstance(obj, dict):
                    continue
                cwd = str(obj.get("cwd") or "").strip()
                if cwd:
                    return cwd
                payload = obj.get("payload")
                if isinstance(payload, dict):
                    p_cwd = str(payload.get("cwd") or "").strip()
                    if p_cwd:
                        return p_cwd
    except (OSError, ValueError):
        return ""
    return ""


def is_subagent_jsonl(jsonl_path: Path | str) -> bool:
    """Return True for internal Claude/Codex subagent transcripts that must not be harvested."""
    p = Path(jsonl_path)
    if p.name.startswith("agent-"):
        return True
    try:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(5):
                line = fh.readline(65536).strip()
                if not line:
                    continue
                obj = json.loads(line)
                if isinstance(obj, dict) and obj.get("type") == "session_meta":
                    payload = obj.get("payload")
                    if isinstance(payload, dict):
                        src = payload.get("source")
                        if src == "subagent" or (isinstance(src, dict) and "subagent" in src):
                            return True
                break
    except (OSError, ValueError):
        return False
    return False


def is_signal_utterance(text: str) -> bool:
    """Zero-cost gate selecting durable preferences, rules, corrections, and decisions."""
    clean = (text or "").strip()
    if len(clean) < 12 or len(clean) > 2000:
        return False
    if _NOISE_LINE_RE.match(clean):
        return False
    return bool(_SIGNAL_RE.search(clean))


def is_llm_signal_utterance(text: str) -> bool:
    """Slightly broader gate used only when an LLM extractor will filter noise downstream."""
    clean = (text or "").strip()
    if len(clean) < 12 or len(clean) > 2000:
        return False
    if _NOISE_LINE_RE.match(clean):
        return False
    return bool(_SIGNAL_RE.search(clean) or _LLM_SIGNAL_EXTRA_RE.search(clean))


def _infer_heuristic_kind(text: str) -> str:
    low = text.lower()
    if re.search(r"(禁止|必须|总是|永远|不要|别再|\b(?:must|never|always|rule|forbidden)\b)", low):
        return "rule"
    if re.search(r"(偏好|习惯|\b(?:prefer|like to|style)\b)", low):
        return "preference"
    if re.search(r"(决定|改用|选型|\b(?:decided|chose|instead of)\b)", low):
        return "episode"
    return "fact"


def heuristic_extract_candidates(
    utterances: Sequence[str],
    *,
    project: str = "",
) -> list[dict[str, Any]]:
    """Deterministic zero-LLM fallback extracting clean signal utterances for inbox review."""
    out: list[dict[str, Any]] = []
    for u in utterances:
        cleaned = strip_noise_and_echo(u)
        if not is_signal_utterance(cleaned):
            continue
        kind = _infer_heuristic_kind(cleaned)
        scope = "global" if kind in CORE_MEMORY_KINDS or not project else "project"
        out.append({
            "text": cleaned[:500],
            "kind": kind,
            "scope": scope,
            "why": "从用户原话命中长期规则/偏好信号（启发式兜底）",
            "triggers": [],
            "entities": [],
            "tags": ["harvested"],
            "extractor": "harvester-heuristic",
        })
    return out


_GENERIC_ENTITIES = frozenset({"用户", "项目", "系统", "平台", "工具", "产品", "ai", "claude", "codex"})


_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def _is_concrete_entity(entity: str) -> bool:
    if entity in _GENERIC_ENTITIES:
        return False
    if _CJK_CHAR_RE.search(entity):
        return len(entity) >= 2
    return len(entity) >= 3


def _consolidate_same_entity_facts(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge fragmented `fact` candidates sharing any concrete entity and scope in one call."""
    out: list[dict[str, Any]] = []
    out_ents: list[set[str]] = []
    for cand in items:
        if cand.get("kind") != "fact":
            out.append(cand)
            out_ents.append(set())
            continue
        ents = {
            e for e in (str(x or "").strip().lower() for x in (cand.get("entities") or ()))
            if e and _is_concrete_entity(e)
        }
        cand_scope = str(cand.get("scope") or "project")
        match_idx = -1
        if ents:
            for idx, prev in enumerate(out):
                if (
                    prev.get("kind") == "fact"
                    and str(prev.get("scope") or "project") == cand_scope
                    and out_ents[idx]
                    and (ents & out_ents[idx])
                ):
                    match_idx = idx
                    break
        if match_idx == -1:
            out.append(cand)
            out_ents.append(ents)
            continue
        prev = out[match_idx]
        merged_text = f"{prev['text'].rstrip('。；; ')}；{cand['text']}"
        prev["text"] = merged_text[:800]
        if not prev.get("why") and cand.get("why"):
            prev["why"] = cand["why"]
        prev["triggers"] = _clean_str_list(list(prev.get("triggers") or ()) + list(cand.get("triggers") or ()), limit=12)
        prev["entities"] = _clean_str_list(list(prev.get("entities") or ()) + list(cand.get("entities") or ()), limit=10)
        prev["tags"] = _clean_str_list(list(prev.get("tags") or ()) + list(cand.get("tags") or ()), limit=8, tag_mode=True)
        out_ents[match_idx] |= ents
    return out


def _build_harvest_prompts(utterances: Sequence[str], *, project: str = "") -> tuple[str, str]:
    proj_hint = project or "未指定具体项目（若无明显跨项目全局意愿请谨慎判断）"
    sys_p = (
        "你是高精度的工程长期记忆提炼器。只提炼未来新会话仍具备复用价值的持久知识，常规问答与临时操作返回空列表；"
        "同一产品的定位与功能介绍以及同一句发言中的并列约束必须合并为 1 条高密度陈述，彼此独立的规则或目标各自保留 1 条。\n\n"
        "【允许抽取的两类记忆】：\n"
        "1. `scope=\"global\"`（长期全局记忆）：仅限用户在全部项目/长期工作中明确生效的个人准则、禁令或明确弃用声明；若仅针对当前仓库或单次任务，严禁标为 global。\n"
        "2. `scope=\"project\"`（项目级长期记忆）：在具体项目上下文中，应保留：\n"
        "   - 核心架构/产品定位现状、关键能力与技术栈事实（同一产品合为 1 条总述）；\n"
        "   - 核心风控/收益/质量目标，以及已发生的策略或筛选条件调整历史节点（含在确认问句中陈述的既成变更）；\n"
        "   - 硬性业务参数、阈值、性能/硬件吞吐规格指标、固定基础设施域名与对外接口契约；\n"
        "   - 具体操作原因背后可跨日复用的通用业务边界规则（剥离具体执行日期与一次性目标主机后抽象成一般规则），以及用户明确指定的持久界面设计约束。\n\n"
        "【必须忽略的 5 类内容】：\n"
        "- ① 单轮会话中的指代消歧、环境澄清或临时估算前提；\n"
        "- ② 一次性部署到特定主机、排错排查/结果核查、探索调研中尚未定型的想法、或临时展示排版与测试样例微调；\n"
        "- ③ 随版本快速演进的外部模型代号、第三方路由映射或短期价格套餐对比；\n"
        "- ④ 缺乏可执行约束的泛泛套话（如通用质量要求、通用流程口号）或同一对象的拆碎重复条；\n"
        "- ⑤ 系统提示词、项目规范文档内容或终端警告日志。\n\n"
        "【输出规范】：\n"
        "- `text`、`why`、`triggers` 统一使用简洁自然的简体中文（保留必要英文标识符、数字、域名、阈值）。\n"
        "- 给出 `durability`（\"high\"|\"medium\"|\"low\"）：\n"
        "  * \"high\"：全局长期准则/禁令/弃用声明，或项目核心现状总述、战略目标、历史重要变更、硬性业务/性能参数、固定域名/接口契约、持久界面红线与通用边界规则（只有 \"high\" 会被保留）；\n"
        "  * \"medium\"：版本化的模型/代理配置、展示文稿补充或同一对象的拆碎子条（将被过滤）；\n"
        "  * \"low\"：一次性提问、排错或闲聊（将被过滤）。\n"
        '仅返回严格 JSON：{"candidates": [{"text": "...", "kind": "preference|rule|fact|procedure|episode", '
        '"scope": "global|project", "durability": "high", "why": "...", "triggers": ["..."], "entities": ["..."], "tags": ["..."]}]}\n'
        '若无长期记忆价值，返回 {"candidates": []}。'
    )
    joined = "\n".join(f"- {u[:600]}" for u in utterances[:20])
    usr_p = f"Project: {proj_hint}\nUser utterances:\n{joined}"
    return sys_p, usr_p


def extract_candidates(
    utterances: Sequence[str],
    *,
    project: str = "",
    llm_fn: LLMCallable | None = None,
    config_dir: Path | str | None = None,
    use_llm: bool = True,
) -> list[dict[str, Any]]:
    cleaned = [c for c in (strip_noise_and_echo(u) for u in utterances) if c]
    if not cleaned:
        return []

    caller = llm_fn
    if caller is None and use_llm:
        if config_dir is not None and is_incognito_active(resolve_config_dir(config_dir) / "memory"):
            return []
        if project:
            pk, _, _ = resolve_project_key(project)
            if is_project_private(pk or project, config_dir=config_dir, project_path=project):
                return []
        cfg = resolve_console_llm_params(config_dir)
        if cfg.get("ready"):
            caller = build_http_llm_caller(
                base_url=str(cfg["base_url"]),
                model=str(cfg["model"]),
                api_key=str(cfg.get("api_key") or ""),
                protocol=str(cfg.get("protocol") or "openai"),
                disable_thinking=bool(cfg.get("disable_thinking", False)),
                max_tokens=min(2048, int(cfg.get("max_tokens") or 2048)),
            )

    if caller is None:
        if use_llm and not is_heuristic_fallback_enabled():
            return []
        signals = [u for u in cleaned if is_signal_utterance(u)]
        return heuristic_extract_candidates(signals, project=project) if signals else []

    signals = [u for u in cleaned if is_llm_signal_utterance(u)]
    if not signals:
        return []

    # Micro-batch: <=20 utterances and <=8000 chars per LLM call so no signal is silently dropped.
    batches: list[list[str]] = []
    cur: list[str] = []
    cur_chars = 0
    for s in signals:
        piece = s[:600]
        if cur and (len(cur) >= 20 or cur_chars + len(piece) > 8000):
            batches.append(cur)
            cur, cur_chars = [], 0
        cur.append(piece)
        cur_chars += len(piece)
    if cur:
        batches.append(cur)

    out: list[dict[str, Any]] = []
    max_llm_batches = 12
    fallback_on = is_heuristic_fallback_enabled()
    for b_idx, batch in enumerate(batches):
        if b_idx >= max_llm_batches:
            if fallback_on:
                out.extend(heuristic_extract_candidates(batch, project=project))
            continue
        sys_p, usr_p = _build_harvest_prompts(batch, project=project)
        try:
            raw = caller(sys_p, usr_p)
            parsed = _extract_json_object(raw)
            raw_cands = parsed.get("candidates")
            if not isinstance(raw_cands, list):
                if fallback_on:
                    out.extend(heuristic_extract_candidates(batch, project=project))
                continue
        except Exception:  # noqa: BLE001
            if fallback_on:
                out.extend(heuristic_extract_candidates(batch, project=project))
            continue

        for item in raw_cands[:15]:
            if not isinstance(item, dict):
                continue
            dur = str(item.get("durability") or "").strip().lower()
            if dur and dur != "high":
                continue
            txt = strip_noise_and_echo(str(item.get("text") or ""))
            if len(txt) < 8:
                continue
            kind = str(item.get("kind") or "fact").strip().lower()
            if kind not in VALID_MEMORY_KINDS or kind == "errata":
                kind = "fact"
            scope = str(item.get("scope") or "").strip().lower()
            if scope not in {"global", "project"}:
                scope = "global" if (kind in CORE_MEMORY_KINDS or not project) else "project"
            if project and scope == "global" and not _has_explicit_durable_global_intent(batch, txt):
                scope = "project"
            out.append({
                "text": txt[:800],
                "kind": kind,
                "scope": scope,
                "why": strip_noise_and_echo(str(item.get("why") or ""))[:240],
                "triggers": _clean_str_list([strip_noise_and_echo(str(x)) for x in (item.get("triggers") or ())], limit=12),
                "entities": _clean_str_list([strip_noise_and_echo(str(x)) for x in (item.get("entities") or ())], limit=10),
                "tags": _clean_str_list([strip_noise_and_echo(str(x)) for x in (item.get("tags") or ())], limit=8, tag_mode=True),
                "extractor": "harvester-llm",
            })
    return _consolidate_same_entity_facts(out)


_STRONG_GLOBAL_INTENT_RE = re.compile(
    r"(?:以后|今后|永远|总是|不要再|别再|禁止|必须|弃用|所有项目|全局|红线|长期|统一|"
    r"\b(?:always|never|must|forbid|forbidden|all projects|deprecated|permanently)\b)",
    re.I,
)


def _text_token_set(text: str) -> set[str]:
    low = (text or "").lower()
    tokens = set(re.findall(r"[a-z0-9_./-]{2,}", low))
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", text or ""):
        for idx in range(len(chunk) - 1):
            tokens.add(chunk[idx : idx + 2])
    return tokens


def _has_explicit_durable_global_intent(source_utterances: Sequence[str], candidate_text: str) -> bool:
    """Check candidate text and overlapping source utterances for explicit cross-session global intent."""
    if _STRONG_GLOBAL_INTENT_RE.search(candidate_text or ""):
        return True
    cand_tokens = _text_token_set(candidate_text)
    for u in source_utterances:
        if not u or not _STRONG_GLOBAL_INTENT_RE.search(u):
            continue
        if not cand_tokens:
            return True
        u_tokens = _text_token_set(u)
        overlap = len(cand_tokens & u_tokens)
        if overlap >= 2 or (len(cand_tokens) == 1 and overlap == 1):
            return True
    return False


def _pending_global_fp(kind: str, text: str) -> str:
    norm = re.sub(r"[\W_]+", "", (text or "").lower())
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]
    return f"{kind}:{digest}"


def _load_harvest_state(state_path: Path) -> dict[str, Any]:
    if not state_path.is_file():
        return {"files": {}, "git": {}, "pending_global": {}}
    try:
        loaded = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            loaded.setdefault("files", {})
            loaded.setdefault("dsh_files", {})
            loaded.setdefault("git", {})
            loaded.setdefault("pending_global", {})
            return loaded
    except (OSError, ValueError):
        pass
    return {"files": {}, "dsh_files": {}, "git": {}, "pending_global": {}}


def _save_harvest_state(state_path: Path, state: dict[str, Any]) -> None:
    pending = state.get("pending_global")
    if isinstance(pending, dict):
        cutoff = time.time() - (60 * 86400)
        state["pending_global"] = {
            k: v for k, v in pending.items()
            if isinstance(v, dict) and float(v.get("last_seen") or 0.0) >= cutoff
        }
    atomic_write_text(state_path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def _persist_candidates(
    eng: MemoryEngine,
    candidates: Sequence[dict[str, Any]],
    *,
    project_key: str,
    agent_name: str,
    dry_run: bool,
    harvest_state: dict[str, Any] | None = None,
    session_id: str = "",
    source_utterances: Sequence[str] = (),
) -> dict[str, Any]:
    queued = 0
    saved_direct = 0
    skipped_rejected = 0
    duplicates = 0
    deferred_global = 0
    state_mutated = False
    previews: list[dict[str, Any]] = []

    inbox_only = is_inbox_only_mode()
    pending = harvest_state.setdefault("pending_global", {}) if (harvest_state is not None and not dry_run) else None
    now_ts = time.time()

    for c in candidates:
        kind = str(c.get("kind") or "fact")
        scope = str(c.get("scope") or ("project" if project_key else "global"))
        proj = project_key if scope == "project" else ""
        extractor = str(c.get("extractor") or "harvester-heuristic")
        if scope == "project" and not proj:
            scope = "global"

        previews.append({
            "kind": kind,
            "scope": scope,
            "project": proj,
            "text": c["text"],
            "why": c.get("why") or "",
            "triggers": c.get("triggers") or [],
            "extractor": extractor,
        })
        if dry_run:
            continue

        if eng.is_recently_rejected(c["text"], ttl_days=30):
            skipped_rejected += 1
            continue

        # Cross-session recurrence / candidate-linked strong-intent gate for global preferences & rules.
        if (
            pending is not None
            and session_id
            and scope == "global"
            and kind in {"preference", "rule"}
            and not _has_explicit_durable_global_intent(source_utterances, c["text"])
        ):
            fp = _pending_global_fp(kind, c["text"])
            entry = pending.get(fp)
            seen_sessions = list(entry.get("sessions") or []) if isinstance(entry, dict) else []
            if session_id not in seen_sessions:
                seen_sessions.append(session_id)
                pending[fp] = {"sessions": seen_sessions[-8:], "last_seen": now_ts}
                state_mutated = True
            if len(seen_sessions) < 2:
                deferred_global += 1
                continue
            pending.pop(fp, None)
            state_mutated = True

        must_inbox = inbox_only or (kind in CORE_MEMORY_KINDS) or (extractor == "harvester-heuristic")
        if must_inbox:
            note, meta = eng.save_to_inbox(
                c["text"],
                kind=kind,
                scope=scope,
                project=proj,
                agent=agent_name,
                why=str(c.get("why") or ""),
                triggers=c.get("triggers") or (),
                entities=c.get("entities") or (),
                tags=c.get("tags") or (),
                author=agent_name,
                extra_fm={"harvest_extractor": extractor},
            )
            act = meta.get("action")
            if act == "queued_inbox" and note is not None:
                queued += 1
            elif act == "skipped_rejected":
                skipped_rejected += 1
            else:
                duplicates += 1
        else:
            _note, meta = eng.save(
                c["text"],
                kind=kind,
                scope=scope,
                project=proj,
                agent=agent_name,
                why=str(c.get("why") or ""),
                triggers=c.get("triggers") or (),
                entities=c.get("entities") or (),
                tags=c.get("tags") or (),
                author=agent_name,
                pinned=False,
                trust_tier=TRUST_TIER_OBSERVED,
                extra_fm={"harvest_extractor": extractor},
            )
            if meta.get("action") == "merged":
                duplicates += 1
            else:
                saved_direct += 1

    return {
        "candidates": len(candidates),
        "queued_inbox": queued,
        "saved_direct": saved_direct,
        "skipped_rejected": skipped_rejected,
        "duplicates": duplicates,
        "deferred_global": deferred_global,
        "state_mutated": state_mutated,
        "previews": previews,
    }


def harvest_claude_transcript(
    transcript_path: Path | str,
    *,
    config_dir: Path | str | None = None,
    project: str = "",
    llm_fn: LLMCallable | None = None,
    use_llm: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Incrementally harvest user utterances from a Claude Code JSONL transcript."""
    if not is_harvest_enabled():
        return {"skipped": True, "reason": "harvest disabled (WCTX_MEMORY_HARVEST=0)"}

    cfg_dir = resolve_config_dir(config_dir)
    mem_root = cfg_dir / "memory"
    if is_incognito_active(mem_root):
        return {"skipped": True, "reason": "incognito mode active"}

    proj_key = ""
    if project:
        pk, _, _ = resolve_project_key(project)
        proj_key = pk or project
    if is_project_private(proj_key, config_dir=cfg_dir, project_path=project):
        return {"skipped": True, "reason": "project marked private in console.json"}

    tp = Path(transcript_path).expanduser().resolve()
    if not tp.is_file():
        return {"skipped": True, "reason": f"transcript not found: {tp}"}
    if is_subagent_jsonl(tp):
        return {"skipped": True, "reason": "subagent transcript"}
    sess_cwd = _extract_jsonl_cwd(tp)
    if sess_cwd:
        sess_pk, _, _ = resolve_project_key(sess_cwd)
        if is_project_private(sess_pk, config_dir=cfg_dir, project_path=sess_cwd):
            return {"skipped": True, "reason": "project marked private in console.json"}

    mem_root.mkdir(parents=True, exist_ok=True)
    lock_path = mem_root / ".harvest.lock"
    try:
        with file_lock(lock_path, blocking=False):
            state_path = mem_root / ".harvest_state.json"
            state = _load_harvest_state(state_path)
            fkey = str(tp)
            prev_offset = int((state["files"] or {}).get(fkey) or 0)
            utterances, new_offset = parse_jsonl_utterances(tp, start_offset=prev_offset)
            cands = extract_candidates(
                utterances,
                project=proj_key,
                llm_fn=llm_fn,
                config_dir=cfg_dir,
                use_llm=use_llm,
            )
            eng = MemoryEngine(mem_root, flat_layout=False, scrub_fn=apply_secret_scrub)
            summary = _persist_candidates(
                eng,
                cands,
                project_key=proj_key,
                agent_name="claude",
                dry_run=dry_run,
                harvest_state=state,
                session_id=f"claude:{fkey}",
                source_utterances=utterances,
            )
            if not dry_run and (new_offset != prev_offset or summary.get("state_mutated")):
                state["files"][fkey] = new_offset
                _save_harvest_state(state_path, state)
            return {
                "channel": "claude",
                "transcript": str(tp),
                "utterances_scanned": len(utterances),
                "dry_run": dry_run,
                **summary,
            }
    except (BlockingIOError, RuntimeError) as exc:
        if isinstance(exc, RuntimeError) and "lock" not in str(exc).lower() and not isinstance(exc.__cause__, BlockingIOError):
            raise
        return {"skipped": True, "reason": "harvest_locked"}


def harvest_codex_sessions(
    codex_dir: Path | str | None = None,
    *,
    config_dir: Path | str | None = None,
    project: str = "",
    max_files: int = 20,
    llm_fn: LLMCallable | None = None,
    use_llm: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Incrementally harvest user utterances from Codex JSONL session logs."""
    if not is_harvest_enabled():
        return {"skipped": True, "reason": "harvest disabled (WCTX_MEMORY_HARVEST=0)"}

    cfg_dir = resolve_config_dir(config_dir)
    mem_root = cfg_dir / "memory"
    if is_incognito_active(mem_root):
        return {"skipped": True, "reason": "incognito mode active"}

    proj_key = ""
    if project:
        pk, _, _ = resolve_project_key(project)
        proj_key = pk or project
    if is_project_private(proj_key, config_dir=cfg_dir, project_path=project):
        return {"skipped": True, "reason": "project marked private in console.json"}

    root = Path(codex_dir).expanduser().resolve() if codex_dir else (Path.home() / ".codex" / "sessions")
    if not root.is_dir():
        return {"channel": "codex", "scanned_files": 0, "candidates": 0, "queued_inbox": 0}

    files = sorted(
        (p for p in root.rglob("*.jsonl") if p.is_file() and not p.is_symlink() and not is_subagent_jsonl(p)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )[: max(1, int(max_files))]

    mem_root.mkdir(parents=True, exist_ok=True)
    lock_path = mem_root / ".harvest.lock"
    try:
        with file_lock(lock_path, blocking=False):
            state_path = mem_root / ".harvest_state.json"
            state = _load_harvest_state(state_path)
            eng = MemoryEngine(mem_root, flat_layout=False, scrub_fn=apply_secret_scrub)

            total_utt = 0
            total_cands = 0
            total_queued = 0
            total_direct = 0
            total_rej = 0
            total_dup = 0
            skipped_private = 0
            all_previews: list[dict[str, Any]] = []
            state_changed = False

            for fp in files:
                sess_cwd = _extract_jsonl_cwd(fp)
                if sess_cwd:
                    sess_pk, _, _ = resolve_project_key(sess_cwd)
                    if is_project_private(sess_pk, config_dir=cfg_dir, project_path=sess_cwd):
                        skipped_private += 1
                        continue
                fkey = str(fp.resolve())
                prev_offset = int((state["files"] or {}).get(fkey) or 0)
                utterances, new_offset = parse_jsonl_utterances(fp, start_offset=prev_offset)
                total_utt += len(utterances)
                if utterances:
                    cands = extract_candidates(
                        utterances,
                        project=proj_key,
                        llm_fn=llm_fn,
                        config_dir=cfg_dir,
                        use_llm=use_llm,
                    )
                    res = _persist_candidates(
                        eng,
                        cands,
                        project_key=proj_key,
                        agent_name="codex",
                        dry_run=dry_run,
                        harvest_state=state,
                        session_id=f"codex:{fkey}",
                        source_utterances=utterances,
                    )
                    total_cands += res["candidates"]
                    total_queued += res["queued_inbox"]
                    total_direct += res["saved_direct"]
                    total_rej += res["skipped_rejected"]
                    total_dup += res["duplicates"]
                    all_previews.extend(res["previews"])
                    if not dry_run and res.get("state_mutated"):
                        state_changed = True
                if not dry_run and new_offset != prev_offset:
                    state["files"][fkey] = new_offset
                    state_changed = True

            if state_changed:
                _save_harvest_state(state_path, state)

            return {
                "channel": "codex",
                "scanned_files": len(files),
                "utterances_scanned": total_utt,
                "candidates": total_cands,
                "queued_inbox": total_queued,
                "saved_direct": total_direct,
                "skipped_rejected": total_rej,
                "skipped_private": skipped_private,
                "duplicates": total_dup,
                "dry_run": dry_run,
                "previews": all_previews,
            }
    except (BlockingIOError, RuntimeError) as exc:
        if isinstance(exc, RuntimeError) and "lock" not in str(exc).lower() and not isinstance(exc.__cause__, BlockingIOError):
            raise
        return {"skipped": True, "reason": "harvest_locked"}


def harvest_dsh_sessions(
    dsh_dir: Path | str | None = None,
    *,
    config_dir: Path | str | None = None,
    project: str = "",
    max_files: int = 20,
    llm_fn: LLMCallable | None = None,
    use_llm: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Incrementally harvest human utterances from DeepSeek Harness `session.v*.jsonl.zstd` logs."""
    if not is_harvest_enabled():
        return {"skipped": True, "reason": "harvest disabled (WCTX_MEMORY_HARVEST=0)"}

    cfg_dir = resolve_config_dir(config_dir)
    mem_root = cfg_dir / "memory"
    if is_incognito_active(mem_root):
        return {"skipped": True, "reason": "incognito mode active"}

    explicit_proj = ""
    if project:
        pk, _, _ = resolve_project_key(project)
        explicit_proj = pk or project
        if is_project_private(explicit_proj, config_dir=cfg_dir, project_path=project):
            return {"skipped": True, "reason": "project marked private in console.json"}

    root = Path(dsh_dir).expanduser().resolve() if dsh_dir else (Path.home() / ".dsh" / "sessions")
    if not root.is_dir():
        return {"channel": "dsh", "scanned_files": 0, "candidates": 0, "queued_inbox": 0}

    candidates_files: list[Path] = []
    for pat in ("session.v*.jsonl.zstd", "session.v*.jsonl"):
        for p in root.rglob(pat):
            if p.is_file() and not p.is_symlink():
                candidates_files.append(p)
    files = sorted(
        candidates_files,
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )[: max(1, int(max_files))]

    mem_root.mkdir(parents=True, exist_ok=True)
    lock_path = mem_root / ".harvest.lock"
    try:
        with file_lock(lock_path, blocking=False):
            state_path = mem_root / ".harvest_state.json"
            state = _load_harvest_state(state_path)
            dsh_state = state.setdefault("dsh_files", {})
            eng = MemoryEngine(mem_root, flat_layout=False, scrub_fn=apply_secret_scrub)

            total_utt = 0
            total_cands = 0
            total_queued = 0
            total_direct = 0
            total_rej = 0
            total_dup = 0
            skipped_private = 0
            all_previews: list[dict[str, Any]] = []
            state_changed = False

            for fp in files:
                fkey = str(fp.resolve())
                try:
                    st = fp.stat()
                except OSError:
                    continue
                prev = dsh_state.get(fkey) if isinstance(dsh_state.get(fkey), dict) else {}
                if prev and int(prev.get("mtime_ns") or 0) == st.st_mtime_ns and int(prev.get("size") or -1) == st.st_size:
                    continue
                prev_line = int(prev.get("line_count") or 0) if prev else 0
                utterances, new_line, meta = parse_dsh_session_utterances(fp, start_line=prev_line)
                sess_cwd = str(meta.get("cwd") or "").strip()
                sess_cwd_pk = resolve_project_key(sess_cwd)[0] if sess_cwd else ""
                sess_proj = explicit_proj or sess_cwd_pk
                if is_project_private(sess_proj, config_dir=cfg_dir, project_path=sess_cwd) or (
                    sess_cwd_pk and is_project_private(sess_cwd_pk, config_dir=cfg_dir, project_path=sess_cwd)
                ):
                    skipped_private += 1
                    continue

                total_utt += len(utterances)
                if utterances:
                    cands = extract_candidates(
                        utterances,
                        project=sess_proj,
                        llm_fn=llm_fn,
                        config_dir=cfg_dir,
                        use_llm=use_llm,
                    )
                    res = _persist_candidates(
                        eng,
                        cands,
                        project_key=sess_proj,
                        agent_name="dsh",
                        dry_run=dry_run,
                        harvest_state=state,
                        session_id=f"dsh:{meta.get('session_id') or fkey}",
                        source_utterances=utterances,
                    )
                    total_cands += res["candidates"]
                    total_queued += res["queued_inbox"]
                    total_direct += res["saved_direct"]
                    total_rej += res["skipped_rejected"]
                    total_dup += res["duplicates"]
                    all_previews.extend(res["previews"])
                    if not dry_run and res.get("state_mutated"):
                        state_changed = True
                if not dry_run:
                    dsh_state[fkey] = {
                        "mtime_ns": st.st_mtime_ns,
                        "size": st.st_size,
                        "line_count": new_line,
                    }
                    state_changed = True

            if state_changed:
                _save_harvest_state(state_path, state)

            return {
                "channel": "dsh",
                "scanned_files": len(files),
                "utterances_scanned": total_utt,
                "candidates": total_cands,
                "queued_inbox": total_queued,
                "saved_direct": total_direct,
                "skipped_rejected": total_rej,
                "skipped_private": skipped_private,
                "duplicates": total_dup,
                "dry_run": dry_run,
                "previews": all_previews,
            }
    except (BlockingIOError, RuntimeError) as exc:
        if isinstance(exc, RuntimeError) and "lock" not in str(exc).lower() and not isinstance(exc.__cause__, BlockingIOError):
            raise
        return {"skipped": True, "reason": "harvest_locked"}


def _read_new_git_commits(
    repo_root: Path,
    *,
    last_sha: str = "",
    max_commits: int = 30,
) -> tuple[list[str], str]:
    rev_range = f"{last_sha}..HEAD" if last_sha else f"-n{max(1, int(max_commits))}"
    cmd = [
        "git",
        "-C",
        str(repo_root),
        "log",
        "--no-merges",
        "--format=%H%x1f%s%x1f%b%x1e",
    ]
    if last_sha:
        cmd.extend([rev_range, f"-n{max(1, int(max_commits))}"])
    else:
        cmd.append(rev_range)

    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
    if proc.returncode != 0 and last_sha:
        # Cursor SHA might have been rebased/gc'd; reset safely to recent commits
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "log", "--no-merges", f"-n{max(1, int(max_commits))}", "--format=%H%x1f%s%x1f%b%x1e"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    if proc.returncode != 0 or not proc.stdout:
        return [], last_sha

    records = [r.strip("\n\r ") for r in proc.stdout.split("\x1e") if r.strip()]
    if not records:
        return [], last_sha

    newest_sha = ""
    messages: list[str] = []
    for rec in records:
        parts = rec.split("\x1f", 2)
        if not parts:
            continue
        sha = parts[0].strip()
        subj = parts[1].strip() if len(parts) > 1 else ""
        body = parts[2].strip() if len(parts) > 2 else ""
        if not newest_sha and sha:
            newest_sha = sha
        if not subj or _TRIVIAL_COMMIT_RE.match(subj):
            continue
        combined = strip_noise_and_echo(f"{subj}: {body}" if body else subj)
        if combined:
            messages.append(combined)
    return messages, (newest_sha or last_sha)


def harvest_git_commits(
    repo_path: Path | str,
    *,
    config_dir: Path | str | None = None,
    max_commits: int = 30,
    llm_fn: LLMCallable | None = None,
    use_llm: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Incrementally harvest durable engineering decisions/rules from Git commit history."""
    if not is_harvest_enabled():
        return {"skipped": True, "reason": "harvest disabled (WCTX_MEMORY_HARVEST=0)"}

    rp = Path(repo_path).expanduser().resolve()
    if not (rp / ".git").exists():
        return {"skipped": True, "reason": f"not a git repository: {rp}"}

    cfg_dir = resolve_config_dir(config_dir)
    mem_root = cfg_dir / "memory"
    if is_incognito_active(mem_root):
        return {"skipped": True, "reason": "incognito mode active"}

    proj_key, _, _ = resolve_project_key(rp)
    if is_project_private(proj_key, config_dir=cfg_dir, project_path=str(rp)):
        return {"skipped": True, "reason": "project marked private in console.json"}

    mem_root.mkdir(parents=True, exist_ok=True)
    lock_path = mem_root / ".harvest.lock"
    try:
        with file_lock(lock_path, blocking=False):
            state_path = mem_root / ".harvest_state.json"
            state = _load_harvest_state(state_path)
            rkey = str(rp)
            last_sha = str((state["git"] or {}).get(rkey) or "")
            msgs, new_sha = _read_new_git_commits(rp, last_sha=last_sha, max_commits=max_commits)
            cands = extract_candidates(
                msgs,
                project=proj_key,
                llm_fn=llm_fn,
                config_dir=cfg_dir,
                use_llm=use_llm,
            )
            eng = MemoryEngine(mem_root, flat_layout=False, scrub_fn=apply_secret_scrub)
            summary = _persist_candidates(
                eng,
                cands,
                project_key=proj_key,
                agent_name="git",
                dry_run=dry_run,
                harvest_state=state,
                session_id=f"git:{rkey}",
                source_utterances=msgs,
            )
            if not dry_run and ((new_sha and new_sha != last_sha) or summary.get("state_mutated")):
                if new_sha:
                    state["git"][rkey] = new_sha
                _save_harvest_state(state_path, state)
            return {
                "channel": "git",
                "repo": str(rp),
                "project": proj_key,
                "commits_scanned": len(msgs),
                "dry_run": dry_run,
                **summary,
            }
    except (BlockingIOError, RuntimeError) as exc:
        if isinstance(exc, RuntimeError) and "lock" not in str(exc).lower() and not isinstance(exc.__cause__, BlockingIOError):
            raise
        return {"skipped": True, "reason": "harvest_locked"}


def run_claude_harvest_hook(
    *,
    config_dir: Path | str | None = None,
    project: str | None = None,
    stdin_text: str | None = None,
    background: bool = True,
) -> tuple[str, int]:
    """Handle Claude Code `PreCompact`/`SessionEnd` hook, exiting in <150ms by detaching."""
    if not is_harvest_enabled():
        return "{}", 0

    try:
        raw_stdin = stdin_text if stdin_text is not None else ("" if sys.stdin.isatty() else sys.stdin.read())
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if not isinstance(payload, dict):
            return "{}", 0
        tp_raw = str(payload.get("transcript_path") or "").strip()
        if not tp_raw:
            return "{}", 0
        tp = Path(tp_raw).expanduser()
        if not tp.is_file():
            return "{}", 0

        ws = (project or "").strip() or str(payload.get("cwd") or "").strip()
        cfg_dir = resolve_config_dir(config_dir)

        if not background:
            harvest_claude_transcript(tp, config_dir=cfg_dir, project=ws, use_llm=True)
            return "{}", 0

        cmd = [
            sys.executable,
            "-m",
            "wiki_context",
            "memory",
            "harvest",
            "--claude-transcript",
            str(tp.resolve()),
            "--config-dir",
            str(cfg_dir),
        ]
        if ws:
            cmd.extend(["--project", ws])

        env = os.environ.copy()
        src_root = str(Path(__file__).resolve().parents[1])
        if Path(__file__).resolve().parents[1].name == "src":
            cur_pp = env.get("PYTHONPATH", "")
            if src_root not in cur_pp.split(os.pathsep):
                env["PYTHONPATH"] = f"{src_root}{os.pathsep}{cur_pp}" if cur_pp else src_root

        subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return "{}", 0
    except Exception:
        return "{}", 0
