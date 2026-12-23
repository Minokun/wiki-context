"""Universal Voice / Assistant Gateway Q&A Engine (`gateway_ask`).

Pure Python standard library module implementing:
- Three-tier thinking classification (`auto` / `fast` / `think` / `deep`)
- Speech-friendly text normalization (`sanitize_for_speech`, `StreamingSpeechNormalizer`)
- Bounded concurrency & per-`(uid, session_id)` multi-turn isolation (`GatewaySessionStore`)
- Sync-to-async `handoff` job lifecycle with `Last-Event-ID` SSE replay (`GatewayJob`)
- Authorized remote vault proxy & multi-vault retrieval (`proxy_remote_context`, `multi_vault_context`)
"""

from __future__ import annotations

import json
import queue
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .assistant import (
    _THINKING_HINT_ERROR,
    AssistantCancelled,
    CancelToken,
    FIXED_NO_HIT_TEXT,
    ToolSupportCache,
    _build_cancellable_opener,
    agent_answer,
    answer as assistant_answer,
    is_local_llm_url,
)
from .assistant_tools import (
    AgentToolExecutor,
    EvidencePool,
    validate_sensitive_pool_selection,
)
from .context import Principal
from .net import is_private_or_local_llm_url, resolve_llm_api_key, validate_llm_base_url
from .telemetry import apply_secret_scrub

PROTOCOL_VERSION = "1.0"
VALID_ASK_MODES = frozenset({"auto", "fast", "think", "deep"})
DEFAULT_MAX_ASK_INFLIGHT = 4
DEFAULT_SYNC_DEADLINE_MS = 6000
DEFAULT_JOB_TTL_SEC = 600.0
DEFAULT_MAX_JOBS_PER_PRINCIPAL = 8
DEFAULT_SESSION_TTL_SEC = 1800.0
DEFAULT_MAX_SESSIONS = 256

_DEEP_CUE_RE = re.compile(
    r"深度分析|全面梳理|系统总结|详细对比|整理报告|全景|多维度|深入调研|深度调研|仔细整理|完整梳理"
)
_THINK_CUE_RE = re.compile(
    r"对比|比较一下|区别|优缺点|为什么|根因|原因分析|怎么选|哪个更好|哪个好|风险|推理|分析一下|权衡"
)
_TOPIC_LEAD_RE = re.compile(
    r"^(?:那个|这个|请问|请|帮我|帮忙|麻烦|给我|我想知道|我想问问|想知道|查一下|查一查|搜一下|告诉我)+"
)
_TOPIC_TAIL_RE = re.compile(r"[？?。！!，,\s]+$")

_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]+\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL_RE = re.compile(r"https?://[^\s)\]}>\"']+")
_CITE_RE = re.compile(r"\[(?:\d+|[WS]\d+)\]")
_LINE_RANGE_RE = re.compile(r"\(L\d+(?:-L\d+)?\)")
_HEADING_RE = re.compile(r"(?m)^#{1,6}\s+")
_BLOCKQUOTE_RE = re.compile(r"(?m)^>\s*")
_TABLE_SEP_RE = re.compile(r"(?m)^\s*\|?(?:\s*:?-+:?\s*\|)+\s*$")
_BULLET_RE = re.compile(r"(?m)^[-*•]\s+")
_EMPHASIS_RE = re.compile(r"\*\*|__|~~|\*")
_MULTI_NL_RE = re.compile(r"\n{2,}")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")

_PARTIAL_TAIL_RE = re.compile(
    r"(?:\[(?:\d{0,3}|[WS]\d{0,3}|[^\]]{0,48}(?:\]\([^)]*)?)?|"
    r"\(L\d*(?:-L\d*)?|"
    r"https?://[^\s]{0,60}|"
    r"\*\*?|`{1,3})$"
)


def _resolve_egress_policy(
    token_policy: str,
    *,
    vault_sensitive: bool,
    vault_llm_egress: str = "",
) -> str:
    from .gateway import resolve_effective_llm_egress

    return resolve_effective_llm_egress(
        token_policy,
        vault_sensitive=vault_sensitive,
        vault_llm_egress=vault_llm_egress,
    )


def _resolve_vault_egress(vault_llm_egress: str, *, vault_sensitive: bool) -> str:
    from .gateway import resolve_vault_llm_egress

    return resolve_vault_llm_egress(vault_llm_egress, vault_sensitive=vault_sensitive)


def sanitize_for_speech(text: str, *, max_chars: int = 0) -> str:
    """Convert Markdown/cited answer text into clean spoken prose without secrets or URLs."""
    s = str(text or "")
    if not s.strip():
        return ""
    s = _CODE_FENCE_RE.sub(" ", s)
    s = _INLINE_CODE_RE.sub(r"\1", s)
    s = _MD_IMAGE_RE.sub(lambda m: m.group(1) or "", s)
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _URL_RE.sub("", s)
    s = _CITE_RE.sub("", s)
    s = _LINE_RANGE_RE.sub("", s)
    s = _HEADING_RE.sub("", s)
    s = _BLOCKQUOTE_RE.sub("", s)
    s = _TABLE_SEP_RE.sub("", s)
    s = s.replace("|", "，")
    s = _BULLET_RE.sub("", s)
    s = _EMPHASIS_RE.sub("", s)
    s = _MULTI_NL_RE.sub("。", s)
    s = s.replace("\r", "").replace("\n", "。")
    s = re.sub(r"[。]{2,}", "。", s)
    s = re.sub(r"[，,]\s*。", "。", s)
    s = re.sub(r"([。！？；.!?])\s*。", r"\1", s)
    s = _MULTI_SPACE_RE.sub(" ", s).strip()
    s = apply_secret_scrub(s).strip()
    if max_chars > 0 and len(s) > max_chars:
        window = s[:max_chars]
        best = -1
        for sep in ("。", "！", "？", "；", ".", "!", "?"):
            idx = window.rfind(sep)
            if idx >= max(12, max_chars // 3):
                best = max(best, idx + 1)
        if best > 0:
            s = window[:best].strip()
        else:
            s = window[: max(1, max_chars - 1)].rstrip() + "…"
    return s


class StreamingSpeechNormalizer:
    """Incrementally normalize streamed Markdown chunks into speakable text deltas."""

    def __init__(self) -> None:
        self._buf = ""
        self._in_code_fence = False

    def _clean_fragment(self, text: str) -> str:
        if not text:
            return ""
        s = _INLINE_CODE_RE.sub(r"\1", text)
        s = _MD_IMAGE_RE.sub(lambda m: m.group(1) or "", s)
        s = _MD_LINK_RE.sub(r"\1", s)
        s = _URL_RE.sub("", s)
        s = _CITE_RE.sub("", s)
        s = _LINE_RANGE_RE.sub("", s)
        s = _HEADING_RE.sub("", s)
        s = _BLOCKQUOTE_RE.sub("", s)
        s = _TABLE_SEP_RE.sub("", s)
        s = s.replace("|", "，")
        s = _BULLET_RE.sub("", s)
        s = _EMPHASIS_RE.sub("", s)
        s = s.replace("\r", "")
        s = re.sub(r"\n+", " ", s)
        s = _MULTI_SPACE_RE.sub(" ", s)
        return apply_secret_scrub(s)

    def feed(self, chunk: str) -> str:
        s = str(chunk or "")
        if not s:
            return ""
        self._buf += s
        out_parts: list[str] = []

        while self._buf:
            if self._in_code_fence:
                end_idx = self._buf.find("```")
                if end_idx < 0:
                    if len(self._buf) > 4096:
                        self._buf = self._buf[-256:]
                    break
                self._buf = self._buf[end_idx + 3 :]
                self._in_code_fence = False
                continue

            fence_idx = self._buf.find("```")
            if fence_idx >= 0:
                before = self._buf[:fence_idx]
                if before:
                    out_parts.append(self._clean_fragment(before))
                self._buf = self._buf[fence_idx + 3 :]
                self._in_code_fence = True
                continue

            m = _PARTIAL_TAIL_RE.search(self._buf)
            if m and m.start() < len(self._buf):
                head = self._buf[: m.start()]
                self._buf = self._buf[m.start() :]
                if head:
                    out_parts.append(self._clean_fragment(head))
                break

            out_parts.append(self._clean_fragment(self._buf))
            self._buf = ""
            break

        return "".join(out_parts)

    def flush(self) -> str:
        if not self._buf:
            return ""
        if self._in_code_fence:
            self._buf = ""
            self._in_code_fence = False
            return ""
        rem = self._buf
        self._buf = ""
        return self._clean_fragment(rem)

    def reset(self) -> None:
        self._buf = ""
        self._in_code_fence = False


def extract_topic(question: str, *, max_chars: int = 14) -> str:
    """Extract a short spoken topic label from the user's question."""
    q = apply_secret_scrub(str(question or "").strip())
    q = _TOPIC_LEAD_RE.sub("", q).strip()
    q = _TOPIC_TAIL_RE.sub("", q).strip()
    if not q:
        q = str(question or "").strip()
    if len(q) > max_chars:
        return q[:max_chars].rstrip()
    return q


def classify_ask_mode(question: str, requested_mode: str, *, vault_count: int) -> dict[str, Any]:
    """Resolve requested thinking tier (`auto`/`fast`/`think`/`deep`) into execution parameters."""
    req = str(requested_mode or "auto").strip().lower()
    if req not in VALID_ASK_MODES:
        raise ValueError(f"Unsupported ask mode '{requested_mode}' (expected auto, fast, think, or deep)")

    q = str(question or "").strip()
    if req == "auto":
        if _DEEP_CUE_RE.search(q):
            eff = "deep"
        elif _THINK_CUE_RE.search(q):
            eff = "think"
        else:
            eff = "fast"
    else:
        eff = req

    if eff == "deep":
        return {
            "requested_mode": req,
            "effective_mode": "deep",
            "disable_thinking": False,
            "use_agent": True,
            "eta_ms": 15000,
            "max_rounds": 5,
            "total_timeout_sec": 60.0,
        }
    if eff == "think":
        return {
            "requested_mode": req,
            "effective_mode": "think",
            "disable_thinking": False,
            "use_agent": vault_count > 1,
            "eta_ms": 4500,
            "max_rounds": 3,
            "total_timeout_sec": 25.0,
        }
    return {
        "requested_mode": req,
        "effective_mode": "fast",
        "disable_thinking": True,
        "use_agent": vault_count > 1,
        "eta_ms": 1000,
        "max_rounds": 2,
        "total_timeout_sec": 15.0,
    }


def build_voice_system_instruction(output_profile: dict[str, Any]) -> str:
    """Build optional voice-style system instruction when caller requests spoken formatting."""
    if not isinstance(output_profile, dict):
        return ""
    channel = str(output_profile.get("channel") or "text").strip().lower()
    plain_speech = bool(output_profile.get("plain_speech") is True)
    if channel != "voice" and not plain_speech:
        return ""
    max_chars_raw = output_profile.get("max_chars")
    max_chars = 180
    if isinstance(max_chars_raw, int) and not isinstance(max_chars_raw, bool) and max_chars_raw > 0:
        max_chars = max(60, min(1200, max_chars_raw))
    include_src = bool(output_profile.get("include_source_name", True))
    src_rule = (
        "有依据时可在句中顺带提及文档标题或来源名称，但不要朗读 URL、行号或方括号引用号。"
        if include_src
        else "不要朗读 URL、行号或方括号引用号。"
    )
    return (
        "【语音播报输出要求】\n"
        f"当前输出面向语音播报：先用一句话直接给出结论，再补充 1 到 2 句关键依据，整体尽量控制在 {max_chars} 字以内。"
        "使用自然口语短句，不要使用 Markdown 标题、项目符号列表、代码块或表格。"
        f"{src_rule}"
    )


def _cancellable_json_request(
    url: str,
    *,
    method: str = "GET",
    token: str = "",
    payload: dict[str, Any] | None = None,
    connect_timeout: float = 3.0,
    read_timeout: float = 10.0,
    cancel_token: CancelToken | None = None,
) -> dict[str, Any]:
    tok = cancel_token or CancelToken()
    if tok.is_cancelled:
        raise AssistantCancelled("请求已取消")
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data_bytes: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    opener = _build_cancellable_opener(tok, connect_timeout=connect_timeout)
    try:
        with opener.open(req, timeout=read_timeout) as resp:
            if tok.is_cancelled:
                raise AssistantCancelled("请求已取消")
            raw = resp.read().decode("utf-8", errors="replace").strip()
            parsed = json.loads(raw) if raw else {}
            return parsed if isinstance(parsed, dict) else {"result": parsed}
    except AssistantCancelled:
        raise
    except urllib.error.HTTPError as exc:
        if tok.is_cancelled:
            exc.close()
            raise AssistantCancelled("请求已取消") from None
        err_msg = f"HTTP {exc.code}"
        try:
            err_raw = exc.read().decode("utf-8", errors="replace").strip()
            if err_raw:
                try:
                    err_obj = json.loads(err_raw)
                    if isinstance(err_obj, dict) and err_obj.get("error"):
                        err_msg = str(err_obj["error"])
                except ValueError:
                    err_msg = err_raw[:160]
        except Exception:
            pass
        finally:
            exc.close()
        raise RuntimeError(err_msg) from None


class GatewaySessionStore:
    """In-memory per-`(principal_uid, session_id)` multi-turn history store."""

    def __init__(self, *, ttl_sec: float = DEFAULT_SESSION_TTL_SEC, max_sessions: int = DEFAULT_MAX_SESSIONS) -> None:
        self._lock = threading.Lock()
        self._ttl_sec = float(ttl_sec)
        self._max_sessions = int(max_sessions)
        self._sessions: dict[tuple[str, str], dict[str, Any]] = {}

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, v in self._sessions.items() if (now - float(v.get("updated_at") or 0.0)) > self._ttl_sec]
        for k in expired:
            self._sessions.pop(k, None)
        while len(self._sessions) >= self._max_sessions:
            oldest_k = min(self._sessions, key=lambda k: float(self._sessions[k].get("updated_at") or 0.0))
            self._sessions.pop(oldest_k, None)

    def get_history(self, uid: str, session_id: str) -> list[dict[str, Any]]:
        clean_sid = str(session_id or "").strip()
        if not uid or not clean_sid:
            return []
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            rec = self._sessions.get((uid, clean_sid))
            if not rec:
                return []
            return [dict(t) for t in rec.get("turns") or []]

    def append_turn(self, uid: str, session_id: str, turn: dict[str, Any], *, sensitive: bool) -> None:
        clean_sid = str(session_id or "").strip()
        if sensitive or not uid or not clean_sid:
            return
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            rec = self._sessions.setdefault((uid, clean_sid), {"updated_at": now, "turns": []})
            rec["updated_at"] = now
            turns = rec["turns"]
            turns.append(dict(turn))
            if len(turns) > 4:
                del turns[:-4]


class GatewayJob:
    """Observable, cancellable async Q&A job with buffered SSE event replay."""

    def __init__(
        self,
        *,
        job_id: str,
        owner_uid: str,
        session_id: str,
        question: str,
        topic: str,
        requested_mode: str,
        effective_mode: str,
        vault_ids: list[str],
        vault_names: list[str],
        sensitive: bool,
        ttl_sec: float,
        has_private_vault: bool = False,
    ) -> None:
        self.job_id = job_id
        self.owner_uid = owner_uid
        self.session_id = session_id
        self.question = question
        self.topic = topic
        self.requested_mode = requested_mode
        self.effective_mode = effective_mode
        self.vault_ids = list(vault_ids)
        self.vault_names = list(vault_names)
        self.sensitive = sensitive
        self.has_private_vault = bool(has_private_vault)
        self.status = "running"
        self.phase = "routing"
        self.created_at = time.monotonic()
        self.updated_at = self.created_at
        self.expires_at = self.created_at + ttl_sec
        self.cancel_token = CancelToken()
        self._cond = threading.Condition()
        self._events: list[tuple[int, str, dict[str, Any]]] = []
        self._seq = 0
        self.result: dict[str, Any] | None = None
        self.error: dict[str, Any] | None = None
        self.first_delta_at: float | None = None
        self.elapsed_ms: float = 0.0

    def emit(self, event_name: str, payload: dict[str, Any]) -> int:
        with self._cond:
            if self.status != "running" and event_name not in {"done", "error"}:
                return self._seq
            self._seq += 1
            seq_id = self._seq
            item = dict(payload)
            item.setdefault("job_id", self.job_id)
            if event_name == "delta" and self.first_delta_at is None:
                self.first_delta_at = time.monotonic()
            if event_name == "stage" and item.get("phase"):
                self.phase = str(item["phase"])
            elif event_name == "ack" and item.get("phase"):
                self.phase = str(item["phase"])
            self.updated_at = time.monotonic()
            self._events.append((seq_id, event_name, item))
            self._cond.notify_all()
            return seq_id

    def finish(self, result: dict[str, Any]) -> None:
        with self._cond:
            if self.status != "running":
                return
            self.status = "done"
            self.phase = "done"
            self.elapsed_ms = float(result.get("elapsed_ms") or round((time.monotonic() - self.created_at) * 1000.0, 1))
            res_copy = dict(result)
            res_copy.setdefault("job_id", self.job_id)
            res_copy["status"] = "done"
            self.result = res_copy
            self._seq += 1
            self.updated_at = time.monotonic()
            self._events.append((self._seq, "done", res_copy))
            self._cond.notify_all()

    def fail(self, code: str, message: str, spoken_hint: str, *, retryable: bool = False) -> None:
        with self._cond:
            if self.status != "running":
                return
            self.status = "cancelled" if code == "CANCELLED" else "failed"
            self.phase = self.status
            self.elapsed_ms = round((time.monotonic() - self.created_at) * 1000.0, 1)
            err_obj = {
                "job_id": self.job_id,
                "code": code,
                "error": message,
                "retryable": bool(retryable),
                "spoken_hint": spoken_hint,
            }
            self.error = err_obj
            self._seq += 1
            self.updated_at = time.monotonic()
            self._events.append((self._seq, "error", err_obj))
            self._cond.notify_all()

    def cancel(self, reason: str = "user") -> None:
        self.cancel_token.cancel(reason=reason)
        self.fail("CANCELLED", "问答任务已取消", "好的，先不查了。", retryable=False)

    def snapshot(self) -> dict[str, Any]:
        with self._cond:
            out: dict[str, Any] = {
                "job_id": self.job_id,
                "status": self.status,
                "phase": self.phase,
                "topic": self.topic,
                "requested_mode": self.requested_mode,
                "effective_mode": self.effective_mode,
                "vaults": list(self.vault_ids),
                "vault_names": list(self.vault_names),
                "elapsed_ms": self.elapsed_ms or round((time.monotonic() - self.created_at) * 1000.0, 1),
            }
            if self.result is not None:
                out["result"] = dict(self.result)
            if self.error is not None:
                out["error"] = dict(self.error)
            return out

    def iter_events(
        self,
        *,
        after_seq: int = 0,
        ping_interval: float = 1.0,
        deadline_at: float | None = None,
        check_closed: Callable[[], bool] | None = None,
    ) -> Iterator[tuple[int, str, dict[str, Any] | None]]:
        cursor = max(0, int(after_seq))
        last_ping = time.monotonic()
        while True:
            if check_closed is not None and check_closed():
                return
            now = time.monotonic()
            if deadline_at is not None and now >= deadline_at and self.first_delta_at is None and self.status == "running":
                yield (0, "_deadline", None)
                return
            batch: list[tuple[int, str, dict[str, Any]]] = []
            terminal = False
            with self._cond:
                while True:
                    batch = [ev for ev in self._events if ev[0] > cursor]
                    terminal = self.status != "running"
                    if batch or terminal:
                        break
                    now = time.monotonic()
                    if deadline_at is not None and now >= deadline_at and self.first_delta_at is None:
                        break
                    wait_to = 0.2
                    if deadline_at is not None and self.first_delta_at is None:
                        wait_to = min(wait_to, max(0.01, deadline_at - now))
                    self._cond.wait(timeout=wait_to)
                    if check_closed is not None and check_closed():
                        return
                    if (time.monotonic() - last_ping) >= ping_interval:
                        break
            if batch:
                for seq_id, ev_name, payload in batch:
                    cursor = seq_id
                    yield (seq_id, ev_name, payload)
                last_ping = time.monotonic()
                if terminal and cursor >= self._seq:
                    return
                continue
            if terminal:
                return
            if deadline_at is not None and time.monotonic() >= deadline_at and self.first_delta_at is None:
                yield (0, "_deadline", None)
                return
            if (time.monotonic() - last_ping) >= ping_interval:
                last_ping = time.monotonic()
                yield (0, "ping", None)


class GatewayAskManager:
    """Orchestrates `/v1/capabilities`, remote/multi-vault `/v1/context`, and `/v1/ask` + `/v1/jobs/*`."""

    def __init__(
        self,
        gateway: Any,
        *,
        llm_runtime_provider: Callable[[], dict[str, Any]] | None = None,
        remote_vaults_provider: Callable[[], dict[str, dict[str, Any]]] | None = None,
        max_inflight: int = DEFAULT_MAX_ASK_INFLIGHT,
        job_ttl_sec: float = DEFAULT_JOB_TTL_SEC,
        max_jobs_per_principal: int = DEFAULT_MAX_JOBS_PER_PRINCIPAL,
        tool_support_cache: ToolSupportCache | None = None,
    ) -> None:
        self.gateway = gateway
        self._llm_runtime_provider = llm_runtime_provider
        self._remote_vaults_provider = remote_vaults_provider
        self.max_inflight = max(1, int(max_inflight))
        self.job_ttl_sec = max(30.0, float(job_ttl_sec))
        self.max_jobs_per_principal = max(1, int(max_jobs_per_principal))
        self.tool_support_cache = tool_support_cache or ToolSupportCache()
        self._inflight_sem = threading.BoundedSemaphore(self.max_inflight)
        self._sessions = GatewaySessionStore()
        self._jobs_lock = threading.Lock()
        self._jobs: dict[str, GatewayJob] = {}
        self._idempotency: dict[tuple[str, str], tuple[str, float]] = {}

    def _get_llm_runtime(self) -> dict[str, Any]:
        if self._llm_runtime_provider is None:
            return {}
        try:
            rt = self._llm_runtime_provider()
            return dict(rt) if isinstance(rt, dict) else {}
        except Exception:
            return {}

    def is_ask_ready(self) -> tuple[bool, dict[str, Any]]:
        rt = self._get_llm_runtime()
        base_url = str(rt.get("base_url") or "").strip()
        model = str(rt.get("model") or "").strip()
        protocol = str(rt.get("protocol") or "openai").strip().lower()
        explicit_key = str(rt.get("api_key") or "").strip()
        if not base_url or not model:
            return False, rt
        try:
            norm_base = validate_llm_base_url(base_url)
        except ValueError:
            return False, rt
        api_key = resolve_llm_api_key(norm_base, explicit_key=explicit_key or None, protocol=protocol)
        ready = bool(api_key or is_private_or_local_llm_url(norm_base))
        return ready, rt

    def _get_remote_vaults_raw(self) -> dict[str, dict[str, Any]]:
        if self._remote_vaults_provider is None:
            return {}
        try:
            raw = self._remote_vaults_provider()
            if isinstance(raw, dict):
                return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
        except Exception:
            pass
        return {}

    def _is_local_service_private(self, vid: str, svc: Any) -> bool:
        fn = getattr(self.gateway, "is_service_private", None)
        if callable(fn):
            return bool(fn(vid, svc))
        from .config import is_private_vault

        return is_private_vault(svc.cfg, vault_id=vid, config_dir=getattr(self.gateway, "config_dir", None))

    def _is_remote_meta_private(self, vid: str, rmeta: dict[str, Any]) -> bool:
        from .gateway import RESTRICTED_EGRESS
        from .memory import is_vault_private

        is_sens = bool(rmeta.get("sensitive") is True)
        raw_v_eg = str(rmeta.get("vault_llm_egress") or rmeta.get("llm_egress") or "").strip().lower()
        if is_sens or raw_v_eg in RESTRICTED_EGRESS:
            return True
        return bool(is_vault_private(vid, config_dir=getattr(self.gateway, "config_dir", None)))

    def list_visible_vaults(
        self,
        principal: Principal,
        *,
        token_egress_policy: str,
        has_remote_scope: bool,
        is_direct_loopback: bool = True,
    ) -> list[dict[str, Any]]:
        visible: list[dict[str, Any]] = []
        reload_fn = getattr(self.gateway, "reload_vaults_if_needed", None)
        if callable(reload_fn):
            reload_fn()
        with self.gateway._lock:
            local_items = list(self.gateway.services.items())

        for vid, svc in local_items:
            if not principal.can_access_vault(vid):
                continue
            is_sens = self._is_local_service_private(vid, svc)
            if is_sens and not is_direct_loopback:
                continue
            cfg_fn = getattr(self.gateway, "get_effective_vault_config", None)
            try:
                live_cfg = cfg_fn(vid, svc) if callable(cfg_fn) else svc.cfg
            except Exception:
                continue
            st = svc.tool_status()
            v_egress = _resolve_vault_egress(live_cfg.llm_egress, vault_sensitive=is_sens)
            eff_egress = _resolve_egress_policy(
                token_egress_policy,
                vault_sensitive=is_sens,
                vault_llm_egress=live_cfg.llm_egress,
            )
            dp_raw = getattr(live_cfg, "domain_profile", None)
            dp = dict(dp_raw) if isinstance(dp_raw, dict) else {}
            visible.append({
                "id": vid,
                "name": live_cfg.name,
                "kind": "local",
                "layout": live_cfg.layout,
                "docs": int(st["docs"]),
                "sections": int(st["sections"]),
                "generation_id": st["generation_id"],
                "sensitive": is_sens,
                "vault_llm_egress": v_egress,
                "llm_egress": eff_egress,
                "domain_profile": dp,
                "supports_search": True,
                "supports_list": True,
                "supports_visual": True,
            })

        if has_remote_scope:
            for vid, rmeta in self._get_remote_vaults_raw().items():
                if not principal.can_access_vault(vid):
                    continue
                is_priv_remote = self._is_remote_meta_private(vid, rmeta)
                if is_priv_remote and not is_direct_loopback:
                    continue
                is_sens = bool(rmeta.get("sensitive") is True) or is_priv_remote
                raw_v_eg = str(rmeta.get("vault_llm_egress") or rmeta.get("llm_egress") or "")
                eff_egress = _resolve_egress_policy(
                    token_egress_policy,
                    vault_sensitive=is_sens,
                    vault_llm_egress=raw_v_eg,
                )
                visible.append({
                    "id": vid,
                    "name": str(rmeta.get("name") or vid),
                    "kind": "remote",
                    "layout": str(rmeta.get("layout") or "zh"),
                    "docs": int(rmeta.get("docs") or 0),
                    "sections": int(rmeta.get("sections") or 0),
                    "generation_id": "",
                    "sensitive": is_sens,
                    "vault_llm_egress": raw_v_eg or ("only_local" if is_sens else "undeclared"),
                    "llm_egress": eff_egress,
                    "domain_profile": dict(rmeta.get("domain_profile") or {}),
                    "supports_search": bool(rmeta.get("supports_search", True)),
                })
        return visible

    def _resolve_target_vaults(
        self,
        *,
        requested_vaults: Any,
        principal: Principal,
        token_egress_policy: str,
        has_remote_scope: bool,
        is_direct_loopback: bool = True,
    ) -> tuple[int, dict[str, Any] | list[dict[str, Any]]]:
        reload_fn = getattr(self.gateway, "reload_vaults_if_needed", None)
        if callable(reload_fn):
            reload_fn()
        with self.gateway._lock:
            local_map = dict(self.gateway.services)
        remote_map = self._get_remote_vaults_raw()

        def _build_local_meta(vid: str, svc: Any) -> dict[str, Any]:
            is_sens = self._is_local_service_private(vid, svc)
            cfg_fn = getattr(self.gateway, "get_effective_vault_config", None)
            try:
                live_cfg = cfg_fn(vid, svc) if callable(cfg_fn) else svc.cfg
            except Exception:
                live_cfg = svc.cfg
            v_egress = _resolve_vault_egress(live_cfg.llm_egress, vault_sensitive=is_sens)
            return {
                "id": vid,
                "name": live_cfg.name or vid,
                "kind": "local",
                "svc": svc,
                "sensitive": is_sens,
                "is_private_vault": is_sens,
                "vault_llm_egress": v_egress,
                "llm_egress": _resolve_egress_policy(
                    token_egress_policy,
                    vault_sensitive=is_sens,
                    vault_llm_egress=live_cfg.llm_egress,
                ),
                "domain_profile": dict(getattr(live_cfg, "domain_profile", None) or {}),
                "manual_description": "",
                "supports_search": True,
            }

        def _build_remote_meta(vid: str, rmeta: dict[str, Any]) -> dict[str, Any]:
            is_priv_remote = self._is_remote_meta_private(vid, rmeta)
            is_sens = bool(rmeta.get("sensitive") is True) or is_priv_remote
            raw_v_eg = str(rmeta.get("vault_llm_egress") or rmeta.get("llm_egress") or "")
            eff_egress = _resolve_egress_policy(
                token_egress_policy,
                vault_sensitive=is_sens,
                vault_llm_egress=raw_v_eg,
            )
            return {
                "id": vid,
                "name": str(rmeta.get("name") or vid),
                "kind": "remote",
                "gateway_url": str(rmeta.get("gateway_url") or "").strip().rstrip("/"),
                "remote_vault_id": str(rmeta.get("remote_vault_id") or vid).strip(),
                "token": str(rmeta.get("token") or "").strip(),
                "docs": int(rmeta.get("docs") or 0),
                "sensitive": is_sens,
                "is_private_vault": is_priv_remote,
                "vault_llm_egress": raw_v_eg or ("only_local" if is_sens else "undeclared"),
                "llm_egress": eff_egress,
                "domain_profile": dict(rmeta.get("domain_profile") or {}),
                "manual_description": str(rmeta.get("manual_description") or ""),
                "supports_search": bool(rmeta.get("supports_search", True)),
            }

        req_list: list[str] = []
        is_auto = False
        if requested_vaults is None:
            is_auto = True
        elif isinstance(requested_vaults, str):
            s = requested_vaults.strip()
            if not s or s.lower() == "auto":
                is_auto = True
            else:
                req_list = [s]
        elif isinstance(requested_vaults, list):
            cleaned = [str(x or "").strip() for x in requested_vaults if str(x or "").strip()]
            if not cleaned or (len(cleaned) == 1 and cleaned[0].lower() == "auto"):
                is_auto = True
            else:
                for x in cleaned:
                    if x.lower() != "auto" and x not in req_list:
                        req_list.append(x)
        else:
            return 400, {"code": "INVALID_REQUEST", "error": "vaults 参数格式错误", "spoken_hint": "知识库参数格式不对。"}

        if is_auto:
            all_visible: list[dict[str, Any]] = []
            had_private_only = False
            for vid, svc in local_map.items():
                if not principal.can_access_vault(vid):
                    continue
                if not is_direct_loopback and self._is_local_service_private(vid, svc):
                    had_private_only = True
                    continue
                all_visible.append(_build_local_meta(vid, svc))
            if has_remote_scope:
                for vid, rmeta in remote_map.items():
                    if vid not in local_map and principal.can_access_vault(vid):
                        if not is_direct_loopback and self._is_remote_meta_private(vid, rmeta):
                            had_private_only = True
                            continue
                        all_visible.append(_build_remote_meta(vid, rmeta))
            if not all_visible:
                if had_private_only:
                    return 403, {
                        "code": "PRIVATE_LOCAL_ONLY",
                        "error": "All authorized vaults are restricted to direct loopback access",
                        "spoken_hint": "相关知识库仅限本机直连访问。",
                    }
                return 403, {
                    "code": "NO_AUTHORIZED_VAULTS",
                    "error": "当前令牌没有可访问的知识库",
                    "spoken_hint": "当前没有已授权的知识库。",
                }
            # In auto mode, avoid mixing sensitive/only_local vaults with non-sensitive/remote pools.
            non_sens = [
                v for v in all_visible if not v["sensitive"] and v["llm_egress"] not in {"only_local", "forbid"}
            ]
            if non_sens:
                return 200, non_sens
            return 200, [all_visible[0]]

        selected: list[dict[str, Any]] = []
        for vid in req_list:
            if vid in local_map:
                if not principal.can_access_vault(vid):
                    return 403, {
                        "code": "ACCESS_DENIED",
                        "error": f"Access denied to vault '{vid}'",
                        "spoken_hint": "没有权限访问这个知识库。",
                    }
                if not is_direct_loopback and self._is_local_service_private(vid, local_map[vid]):
                    return 403, {
                        "code": "PRIVATE_LOCAL_ONLY",
                        "error": f"Vault '{vid}' is restricted to direct loopback access",
                        "spoken_hint": "这个知识库仅限本机直连访问。",
                    }
                selected.append(_build_local_meta(vid, local_map[vid]))
            elif vid in remote_map:
                if not has_remote_scope:
                    return 403, {
                        "code": "SCOPE_REQUIRED",
                        "error": f"Token lacks 'kb:remote_proxy' scope for remote vault '{vid}'",
                        "spoken_hint": "当前令牌没有访问远程知识库的权限。",
                    }
                if not principal.can_access_vault(vid):
                    return 403, {
                        "code": "ACCESS_DENIED",
                        "error": f"Access denied to vault '{vid}'",
                        "spoken_hint": "没有权限访问这个知识库。",
                    }
                if not is_direct_loopback and self._is_remote_meta_private(vid, remote_map[vid]):
                    return 403, {
                        "code": "PRIVATE_LOCAL_ONLY",
                        "error": f"Vault '{vid}' is restricted to direct loopback access",
                        "spoken_hint": "这个知识库仅限本机直连访问。",
                    }
                selected.append(_build_remote_meta(vid, remote_map[vid]))
            else:
                return 404, {
                    "code": "UNKNOWN_VAULT",
                    "error": f"Unknown vault '{vid}'",
                    "spoken_hint": f"未找到知识库 {vid}。",
                }
        return 200, selected

    def proxy_remote_context(
        self,
        vid: str,
        body: dict[str, Any],
        *,
        principal: Principal,
        has_remote_scope: bool,
        token_egress_policy: str,
        cancel_token: CancelToken | None = None,
        is_direct_loopback: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        if not has_remote_scope:
            return 403, {"error": f"Token lacks 'kb:remote_proxy' scope for remote vault '{vid}'"}
        if not principal.can_access_vault(vid):
            return 403, {"error": f"Access denied to vault '{vid}'"}
        rmeta = self._get_remote_vaults_raw().get(vid)
        if rmeta is None:
            return 404, {"error": f"Unknown vault '{vid}'"}
        if not is_direct_loopback and self._is_remote_meta_private(vid, rmeta):
            return 403, {
                "code": "PRIVATE_LOCAL_ONLY",
                "error": f"Vault '{vid}' is restricted to direct loopback access",
            }
        gw_url = str(rmeta.get("gateway_url") or "").strip().rstrip("/")
        tok = str(rmeta.get("token") or "").strip()
        rvid = str(rmeta.get("remote_vault_id") or vid).strip()
        if not gw_url or not tok:
            return 502, {"error": f"Remote vault '{vid}' is missing gateway URL or credentials"}

        is_sens = bool(rmeta.get("sensitive") is True)
        raw_v_eg = str(rmeta.get("vault_llm_egress") or rmeta.get("llm_egress") or "")
        eff_egress = _resolve_egress_policy(
            token_egress_policy,
            vault_sensitive=is_sens,
            vault_llm_egress=raw_v_eg,
        )
        payload = dict(body)
        payload.pop("user", None)
        payload.pop("groups", None)
        payload.pop("vaults", None)
        payload["vault"] = rvid
        if eff_egress in {"only_local", "forbid"} or is_sens:
            payload["omit_query"] = True

        try:
            out = _cancellable_json_request(
                f"{gw_url}/v1/context",
                method="POST",
                token=tok,
                payload=payload,
                connect_timeout=3.0,
                read_timeout=10.0,
                cancel_token=cancel_token,
            )
        except AssistantCancelled:
            return 499, {"error": "Request cancelled"}
        except Exception as exc:
            return 502, {"error": f"Remote gateway error for '{vid}': {exc}"}

        if isinstance(out, dict) and isinstance(out.get("context_markdown"), str):
            out["context_markdown"] = apply_secret_scrub(out["context_markdown"])
        if isinstance(out, dict):
            out.setdefault("vault_id", vid)
        return 200, out

    def multi_vault_context(
        self,
        requested_vaults: Any,
        body: dict[str, Any],
        *,
        principal: Principal,
        has_remote_scope: bool,
        token_egress_policy: str,
        is_direct_loopback: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        question = str(body.get("question") or "").strip()
        if not question:
            return 400, {"error": "question must not be empty"}
        code, resolved = self._resolve_target_vaults(
            requested_vaults=requested_vaults,
            principal=principal,
            token_egress_policy=token_egress_policy,
            has_remote_scope=has_remote_scope,
            is_direct_loopback=is_direct_loopback,
        )
        if code != 200:
            err_obj = resolved if isinstance(resolved, dict) else {"error": "Vault resolution failed"}
            err_out: dict[str, Any] = {"error": str(err_obj.get("error") or "Vault resolution failed")}
            if err_obj.get("code"):
                err_out["code"] = str(err_obj["code"])
            return code, err_out

        metas = list(resolved)  # type: ignore[arg-type]
        pool_check = validate_sensitive_pool_selection(metas)
        if not pool_check.get("allowed"):
            return 403, {
                "code": "POOL_ISOLATION",
                "error": str(pool_check.get("error") or "Sensitive pool mixing forbidden"),
                "llm_egress": str(pool_check.get("llm_egress") or "only_local"),
                "force_omit_query": True,
                "sensitive": True,
            }

        chosen = metas[:4]
        per_budget = int(body.get("max_tokens") or 1800)
        if len(chosen) > 1:
            per_budget = max(800, min(per_budget, 1200))
        errata_only = bool(body.get("errata_only"))

        def _query_one(meta: dict[str, Any]) -> dict[str, Any]:
            vid = meta["id"]
            if meta["kind"] == "remote":
                r_body = {
                    "question": question,
                    "max_tokens": per_budget,
                }
                if errata_only:
                    r_body["errata_only"] = True
                if isinstance(body.get("focus_terms"), list):
                    r_body["focus_terms"] = body["focus_terms"]
                if isinstance(body.get("expanded_terms"), list):
                    r_body["expanded_terms"] = body["expanded_terms"]
                if bool(pool_check["force_omit_query"]) or bool(body.get("omit_query")):
                    r_body["omit_query"] = True
                st, res = self.proxy_remote_context(
                    vid,
                    r_body,
                    principal=principal,
                    has_remote_scope=has_remote_scope,
                    token_egress_policy=token_egress_policy,
                    is_direct_loopback=is_direct_loopback,
                )
                return {"vault_id": vid, "vault_name": meta["name"], "kind": "remote", "status": st, "res": res}
            svc = meta["svc"]
            args = dict(body)
            args.pop("vaults", None)
            args.pop("vault", None)
            args["max_tokens"] = per_budget
            if bool(pool_check["force_omit_query"]) or bool(meta.get("sensitive")) or str(meta.get("llm_egress") or "") in {"only_local", "forbid"}:
                args["omit_query"] = True
            res = svc.tool_context(args, principal=principal, errata_only=errata_only, vault_id=vid)
            if isinstance(res, dict) and isinstance(res.get("context_markdown"), str):
                res["context_markdown"] = apply_secret_scrub(res["context_markdown"])
            st = 400 if (isinstance(res, dict) and "error" in res) else 200
            return {"vault_id": vid, "vault_name": meta["name"], "kind": "local", "status": st, "res": res}

        t0 = time.perf_counter()
        results: list[dict[str, Any]] = []
        if len(chosen) == 1:
            results.append(_query_one(chosen[0]))
        else:
            with ThreadPoolExecutor(max_workers=min(4, len(chosen))) as pool:
                results.extend(pool.map(_query_one, chosen))

        md_parts: list[str] = []
        vault_results: list[dict[str, Any]] = []
        total_wiki = 0
        total_primary = 0
        total_memory = 0
        total_acl_flt = 0
        for row in results:
            res = row["res"] if isinstance(row["res"], dict) else {}
            st = int(row["status"])
            md = apply_secret_scrub(str(res.get("context_markdown") or ""))
            if st == 200 and md.strip():
                md_parts.append(f"## [{row['vault_id']}] {row['vault_name']}\n\n{md.strip()}")
            total_wiki += int(res.get("wiki_count") or 0)
            total_primary += int(res.get("primary_count") or 0)
            total_memory += int(res.get("memory_count") or 0)
            total_acl_flt += int(res.get("acl_filtered_count") or 0)
            vault_results.append({
                "vault": row["vault_id"],
                "name": row["vault_name"],
                "kind": row["kind"],
                "ok": st == 200,
                "wiki_count": int(res.get("wiki_count") or 0),
                "primary_count": int(res.get("primary_count") or 0),
                "memory_count": int(res.get("memory_count") or 0),
                "error": str(res.get("error") or "") if st != 200 else "",
            })

        merged_md = apply_secret_scrub("\n\n---\n\n".join(md_parts))
        return 200, {
            "question": question,
            "vaults": [m["id"] for m in chosen],
            "context_markdown": merged_md,
            "wiki_count": total_wiki,
            "primary_count": total_primary,
            "memory_count": total_memory,
            "acl_filtered_count": total_acl_flt,
            "sensitive": bool(pool_check["session_is_sensitive"]),
            "force_omit_query": bool(pool_check["force_omit_query"]),
            "llm_egress": str(pool_check.get("llm_egress") or ("only_local" if pool_check["session_is_sensitive"] else "allow")),
            "vault_results": vault_results,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    def _cleanup_jobs_locked(self, now: float) -> None:
        dead_ids = [
            jid
            for jid, j in self._jobs.items()
            if j.status != "running" and now >= j.expires_at
        ]
        for jid in dead_ids:
            self._jobs.pop(jid, None)
        dead_idem = [k for k, (_, exp) in self._idempotency.items() if now >= exp]
        for k in dead_idem:
            self._idempotency.pop(k, None)

    def get_job(self, job_id: str, *, owner_uid: str) -> GatewayJob | None:
        now = time.monotonic()
        with self._jobs_lock:
            self._cleanup_jobs_locked(now)
            job = self._jobs.get(job_id)
            if job is None or job.owner_uid != owner_uid:
                return None
            return job

    def cancel_job(self, job_id: str, *, owner_uid: str) -> GatewayJob | None:
        job = self.get_job(job_id, owner_uid=owner_uid)
        if job is None:
            return None
        job.cancel(reason="user")
        return job

    def close(self) -> None:
        with self._jobs_lock:
            active = [j for j in self._jobs.values() if j.status == "running"]
        for j in active:
            j.cancel(reason="shutdown")

    def start_ask_job(
        self,
        *,
        principal: Principal,
        token_egress_policy: str,
        has_remote_scope: bool,
        body: dict[str, Any],
        client_ip: str = "",
        is_direct_loopback: bool = True,
    ) -> tuple[int, GatewayJob | dict[str, Any]]:
        question = str(body.get("question") or "").strip()
        if not question:
            return 400, {
                "code": "INVALID_REQUEST",
                "error": "question must not be empty",
                "spoken_hint": "请先说出你想查的问题。",
            }

        req_mode = str(body.get("mode") or "auto").strip().lower()
        if req_mode not in VALID_ASK_MODES:
            return 400, {
                "code": "INVALID_MODE",
                "error": f"Unsupported mode '{req_mode}'",
                "spoken_hint": "不支持的问答模式。",
            }

        session_id = str(body.get("session_id") or "").strip()[:80]
        idem_key = str(body.get("idempotency_key") or "").strip()[:128]
        output_profile = body.get("output_profile") if isinstance(body.get("output_profile"), dict) else {}
        voice_instr = build_voice_system_instruction(output_profile)
        speech_max_chars = 0
        if isinstance(output_profile.get("max_chars"), int) and not isinstance(output_profile.get("max_chars"), bool):
            if output_profile["max_chars"] > 0:
                speech_max_chars = max(40, min(1600, int(output_profile["max_chars"])))

        req_vaults = body.get("vaults")
        if req_vaults is None and body.get("vault"):
            req_vaults = [str(body["vault"])]

        v_code, resolved = self._resolve_target_vaults(
            requested_vaults=req_vaults,
            principal=principal,
            token_egress_policy=token_egress_policy,
            has_remote_scope=has_remote_scope,
            is_direct_loopback=is_direct_loopback,
        )
        if v_code != 200:
            return v_code, dict(resolved)  # type: ignore[arg-type]

        selected = list(resolved)  # type: ignore[arg-type]
        pool_check = validate_sensitive_pool_selection(selected)
        if not pool_check.get("allowed"):
            return 403, {
                "code": "POOL_ISOLATION",
                "error": str(pool_check.get("error") or "Sensitive pool mixing forbidden"),
                "spoken_hint": "敏感知识库不能和远程知识库一起查询。",
            }

        session_sensitive = bool(pool_check["session_is_sensitive"])
        force_omit_query = bool(pool_check["force_omit_query"])

        for m in selected:
            if m["llm_egress"] == "forbid" or m.get("vault_llm_egress") == "forbid":
                return 403, {
                    "code": "EGRESS_FORBIDDEN",
                    "error": f"知识库 '{m['id']}' 策略禁止大模型访问 (forbid)",
                    "spoken_hint": "该知识库禁止大模型访问，无法回答。",
                    "llm_egress": "forbid",
                    "force_omit_query": True,
                    "sensitive": True,
                }

        ready, rt = self.is_ask_ready()
        if not ready:
            return 503, {
                "code": "LLM_NOT_CONFIGURED",
                "error": "Gateway Q&A LLM is not configured or missing credentials",
                "spoken_hint": "知识库问答大模型尚未配置，请先在控制台完成配置。",
            }

        base_url = str(rt.get("base_url") or "").strip()
        is_local_model = is_local_llm_url(base_url)
        if session_sensitive and not is_local_model:
            return 403, {
                "code": "EGRESS_FORBIDDEN",
                "error": "敏感或仅本机知识库仅允许本机回环大模型回答",
                "spoken_hint": "敏感知识库仅允许本地模型回答，当前模型配置不可用。",
            }

        now = time.monotonic()
        if idem_key:
            with self._jobs_lock:
                self._cleanup_jobs_locked(now)
                hit = self._idempotency.get((principal.uid, idem_key))
                if hit is not None:
                    existing_job = self._jobs.get(hit[0])
                    if existing_job is not None:
                        return 200, existing_job

        with self._jobs_lock:
            self._cleanup_jobs_locked(now)
            active_for_user = sum(
                1 for j in self._jobs.values() if j.owner_uid == principal.uid and j.status == "running"
            )
            if active_for_user >= self.max_jobs_per_principal:
                return 429, {
                    "code": "TOO_MANY_JOBS",
                    "error": f"Principal '{principal.uid}' reached max active jobs ({self.max_jobs_per_principal})",
                    "retryable": True,
                    "spoken_hint": "你正在进行的知识库查询太多了，请稍等一会。",
                }

        if not self._inflight_sem.acquire(blocking=False):
            return 429, {
                "code": "BUSY",
                "error": f"Gateway Q&A concurrency limit reached ({self.max_inflight})",
                "retryable": True,
                "spoken_hint": "当前知识库问答较忙，请稍后再试。",
            }

        try:
            mode_info = classify_ask_mode(question, req_mode, vault_count=len(selected))
            job_id = f"job_{secrets.token_hex(6)}"
            topic = extract_topic(question)
            vault_ids = [m["id"] for m in selected]
            vault_names = [m["name"] for m in selected]
            has_private_vault = any(bool(m.get("is_private_vault")) for m in selected)
            job = GatewayJob(
                job_id=job_id,
                owner_uid=principal.uid,
                session_id=session_id,
                question=question,
                topic=topic,
                requested_mode=mode_info["requested_mode"],
                effective_mode=mode_info["effective_mode"],
                vault_ids=vault_ids,
                vault_names=vault_names,
                sensitive=session_sensitive,
                ttl_sec=self.job_ttl_sec,
                has_private_vault=has_private_vault,
            )
            with self._jobs_lock:
                self._jobs[job_id] = job
                if idem_key:
                    self._idempotency[(principal.uid, idem_key)] = (job_id, now + self.job_ttl_sec)

            eff_phase = "thinking" if not mode_info["disable_thinking"] else "retrieving"
            ack_hint = (
                "这个问题需要仔细查一下，我先理一理。"
                if mode_info["effective_mode"] == "deep"
                else ("我在知识库里对照查一下，稍等。" if not mode_info["disable_thinking"] else "我在知识库里查一下。")
            )
            job.emit(
                "ack",
                {
                    "requested_mode": mode_info["requested_mode"],
                    "effective_mode": mode_info["effective_mode"],
                    "phase": eff_phase,
                    "eta_ms": mode_info["eta_ms"],
                    "topic": topic,
                    "vaults": vault_ids,
                    "vault_names": vault_names,
                    "spoken_hint": ack_hint,
                },
            )

            t = threading.Thread(
                target=self._run_job_worker,
                kwargs={
                    "job": job,
                    "selected": selected,
                    "mode_info": mode_info,
                    "llm_runtime": rt,
                    "principal": principal,
                    "voice_instr": voice_instr,
                    "speech_max_chars": speech_max_chars,
                    "session_sensitive": session_sensitive,
                    "force_omit_query": force_omit_query,
                    "has_remote_scope": has_remote_scope,
                    "token_egress_policy": token_egress_policy,
                    "client_ip": client_ip,
                },
                name=f"wctx-ask-{job_id}",
                daemon=True,
            )
            t.start()
            return 200, job
        except Exception:
            self._inflight_sem.release()
            raise

    def _run_job_worker(
        self,
        *,
        job: GatewayJob,
        selected: list[dict[str, Any]],
        mode_info: dict[str, Any],
        llm_runtime: dict[str, Any],
        principal: Principal,
        voice_instr: str,
        speech_max_chars: int,
        session_sensitive: bool,
        force_omit_query: bool,
        has_remote_scope: bool,
        token_egress_policy: str,
        client_ip: str,
    ) -> None:
        started = time.monotonic()
        try:
            history = [] if session_sensitive else self._sessions.get_history(principal.uid, job.session_id)
            eff_rt = dict(llm_runtime)
            eff_rt["disable_thinking"] = bool(mode_info["disable_thinking"])

            normalizer = StreamingSpeechNormalizer()
            raw_parts: list[str] = []
            latest_citations: list[dict[str, Any]] = []
            thinking_used = False
            retried_no_think = False

            def _format_sources(cits: list[dict[str, Any]]) -> list[dict[str, Any]]:
                out: list[dict[str, Any]] = []
                for idx, c in enumerate(cits, 1):
                    if not isinstance(c, dict):
                        continue
                    src = str(c.get("source") or "").strip()
                    vid = str(c.get("vault_id") or (selected[0]["id"] if selected else "")).strip()
                    ls = c.get("line_start")
                    le = c.get("line_end")
                    pn = c.get("page_num")
                    if ls is not None and le is not None:
                        loc = f"L{ls}-L{le}"
                    elif pn is not None:
                        loc = f"Page {int(pn) + 1}"
                    else:
                        loc = ""
                    title = Path(src).name if src else str(c.get("heading") or vid)
                    out.append({
                        "n": int(c.get("n") or idx),
                        "vault": vid,
                        "title": title,
                        "source": src,
                        "lines": loc,
                    })
                return out

            def _run_single_vault_pass(run_rt: dict[str, Any]) -> tuple[bool, bool, str]:
                nonlocal raw_parts, latest_citations, thinking_used
                raw_parts = []
                latest_citations = []
                normalizer.reset()
                meta = selected[0]
                vid = meta["id"]
                job.emit("stage", {"phase": "retrieving", "vault_id": vid, "elapsed_ms": round((time.monotonic() - started) * 1000.0, 1)})

                def _retrieve(q: str, ext: list[str] | None) -> dict[str, Any]:
                    args: dict[str, Any] = {"question": q, "max_tokens": 1200}
                    if ext:
                        args["expanded_terms"] = ext
                    if force_omit_query or meta["sensitive"]:
                        args["omit_query"] = True
                    if meta["kind"] == "remote":
                        st, r_out = self.proxy_remote_context(
                            vid,
                            args,
                            principal=principal,
                            has_remote_scope=has_remote_scope,
                            token_egress_policy=token_egress_policy,
                            cancel_token=job.cancel_token,
                        )
                        if st != 200:
                            raise RuntimeError(str(r_out.get("error") or f"Remote retrieval failed ({st})"))
                        return r_out
                    return meta["svc"].tool_context(args, principal=principal)

                saw_thinking_this_pass = False
                for ev_name, payload in assistant_answer(
                    retrieve_fn=_retrieve,
                    question=job.question,
                    history=history,
                    llm_runtime=run_rt,
                    cancel_token=job.cancel_token,
                    total_timeout_sec=mode_info["total_timeout_sec"],
                    extra_system_instruction=voice_instr,
                ):
                    if job.cancel_token.is_cancelled:
                        return False, saw_thinking_this_pass, "cancelled"
                    if ev_name == "evidence" and isinstance(payload, dict):
                        cits = payload.get("citations")
                        if isinstance(cits, list):
                            latest_citations = list(cits)
                    elif ev_name == "thinking":
                        thinking_used = True
                        saw_thinking_this_pass = True
                        job.emit("stage", {"phase": "thinking", "elapsed_ms": round((time.monotonic() - started) * 1000.0, 1)})
                    elif ev_name == "delta":
                        txt_chunk = apply_secret_scrub(str(payload))
                        if not txt_chunk:
                            continue
                        raw_parts.append(txt_chunk)
                        speech_chunk = normalizer.feed(txt_chunk)
                        job.emit("delta", {"text": txt_chunk, "speech_text": speech_chunk})
                    elif ev_name == "error":
                        return False, saw_thinking_this_pass, str(payload or "生成失败")
                    elif ev_name == "done":
                        if isinstance(payload, dict) and isinstance(payload.get("kept_citations"), list):
                            latest_citations = [c for c in payload["kept_citations"] if isinstance(c, dict)]
                        return True, saw_thinking_this_pass, ""
                return False, saw_thinking_this_pass, "上游流提前结束"

            def _run_agent_pass(run_rt: dict[str, Any]) -> tuple[bool, bool, str]:
                nonlocal raw_parts, latest_citations, thinking_used
                raw_parts = []
                latest_citations = []
                normalizer.reset()

                pool = EvidencePool()
                vault_meta = {m["id"]: m for m in selected}
                vault_catalog = [
                    {
                        "id": m["id"],
                        "name": m["name"],
                        "docs": int(m.get("docs") or 0) if m["kind"] == "remote" else int(m["svc"].tool_status().get("docs") or 0),
                        "domain_profile": dict(m.get("domain_profile") or {}),
                        "manual_description": str(m.get("manual_description") or ""),
                        "supports_search": bool(m.get("supports_search", True)),
                    }
                    for m in selected
                ]

                def _local_ctx(vid: str, query: str, focus_terms: list[str] | None, max_tokens: int) -> dict[str, Any]:
                    m = vault_meta[vid]
                    args: dict[str, Any] = {"question": query, "max_tokens": int(max_tokens)}
                    if focus_terms:
                        args["focus_terms"] = list(focus_terms)
                    if force_omit_query or m["sensitive"]:
                        args["omit_query"] = True
                    return m["svc"].tool_context(args, principal=principal)

                def _remote_ctx(
                    vid: str,
                    query: str,
                    focus_terms: list[str] | None,
                    max_tokens: int,
                    omit_q: bool,
                    ctok: CancelToken,
                ) -> dict[str, Any]:
                    args: dict[str, Any] = {"question": query, "max_tokens": int(max_tokens)}
                    if focus_terms:
                        args["focus_terms"] = list(focus_terms)
                    if omit_q:
                        args["omit_query"] = True
                    st, r_out = self.proxy_remote_context(
                        vid,
                        args,
                        principal=principal,
                        has_remote_scope=has_remote_scope,
                        token_egress_policy=token_egress_policy,
                        cancel_token=ctok,
                    )
                    if st != 200:
                        raise RuntimeError(str(r_out.get("error") or f"Remote context failed ({st})"))
                    return r_out

                def _local_read(
                    vid: str,
                    source: str,
                    start_line: int | None,
                    end_line: int | None,
                    page_num: int | None,
                    mode: str,
                ) -> dict[str, Any]:
                    m = vault_meta[vid]
                    args: dict[str, Any] = {"source": source, "mode": mode}
                    if mode == "lines":
                        if page_num is not None:
                            args["page_num"] = int(page_num)
                        else:
                            if start_line is not None:
                                args["start"] = int(start_line)
                            if end_line is not None:
                                args["end"] = int(end_line)
                    if force_omit_query or m["sensitive"]:
                        args["omit_query"] = True
                    return m["svc"].tool_read(args, principal=principal)

                def _remote_read(
                    vid: str,
                    source: str,
                    start_line: int | None,
                    end_line: int | None,
                    page_num: int | None,
                    mode: str,
                    omit_q: bool,
                    ctok: CancelToken,
                ) -> dict[str, Any]:
                    m = vault_meta[vid]
                    payload: dict[str, Any] = {"vault": m["remote_vault_id"], "source": source, "mode": mode}
                    if mode == "lines":
                        if page_num is not None:
                            payload["page_num"] = int(page_num)
                        else:
                            if start_line is not None:
                                payload["start"] = int(start_line)
                            if end_line is not None:
                                payload["end"] = int(end_line)
                    if omit_q:
                        payload["omit_query"] = True
                    return _cancellable_json_request(
                        f"{m['gateway_url']}/v1/read",
                        method="POST",
                        token=m["token"],
                        payload=payload,
                        connect_timeout=3.0,
                        read_timeout=10.0,
                        cancel_token=ctok,
                    )

                def _local_search(vid: str, query: str, k: int, kind: str | None) -> dict[str, Any]:
                    m = vault_meta[vid]
                    args: dict[str, Any] = {"query": query, "k": int(k)}
                    if kind:
                        args["kind"] = kind
                    if force_omit_query or m["sensitive"]:
                        args["omit_query"] = True
                    return m["svc"].tool_search(args, principal=principal)

                def _remote_search(
                    vid: str,
                    query: str,
                    k: int,
                    kind: str | None,
                    omit_q: bool,
                    ctok: CancelToken,
                ) -> dict[str, Any]:
                    m = vault_meta[vid]
                    payload: dict[str, Any] = {"vault": m["remote_vault_id"], "query": query, "k": int(k)}
                    if kind:
                        payload["kind"] = kind
                    if omit_q:
                        payload["omit_query"] = True
                    return _cancellable_json_request(
                        f"{m['gateway_url']}/v1/search",
                        method="POST",
                        token=m["token"],
                        payload=payload,
                        connect_timeout=3.0,
                        read_timeout=10.0,
                        cancel_token=ctok,
                    )

                executor = AgentToolExecutor(
                    pool=pool,
                    vault_meta=vault_meta,
                    force_omit_query=force_omit_query,
                    local_context_fn=_local_ctx,
                    remote_context_fn=_remote_ctx,
                    local_read_fn=_local_read,
                    remote_read_fn=_remote_read,
                    local_search_fn=_local_search,
                    remote_search_fn=_remote_search,
                )

                saw_thinking_this_pass = False
                for ev_name, payload in agent_answer(
                    question=job.question,
                    vault_catalog=vault_catalog,
                    execute_tool=executor.execute,
                    prepare_tool=executor.prepare_call,
                    commit_tool=executor.commit_call,
                    fallback_retrieve_all=executor.fallback_retrieve_all,
                    get_evidence_snapshot=pool.snapshot,
                    history=history,
                    llm_runtime=run_rt,
                    cancel_token=job.cancel_token,
                    tool_support_cache=self.tool_support_cache,
                    max_rounds=mode_info["max_rounds"],
                    total_timeout_sec=mode_info["total_timeout_sec"],
                    extra_system_instruction=voice_instr,
                ):
                    if job.cancel_token.is_cancelled:
                        return False, saw_thinking_this_pass, "cancelled"
                    if ev_name == "tool" and isinstance(payload, dict):
                        if payload.get("status") == "running":
                            job.emit(
                                "stage",
                                {
                                    "phase": "retrieving",
                                    "vault_id": str(payload.get("vault") or ""),
                                    "elapsed_ms": round((time.monotonic() - started) * 1000.0, 1),
                                },
                            )
                    elif ev_name == "evidence" and isinstance(payload, dict):
                        cits = payload.get("citations")
                        if isinstance(cits, list):
                            latest_citations = list(cits)
                    elif ev_name == "thinking":
                        thinking_used = True
                        saw_thinking_this_pass = True
                        job.emit("stage", {"phase": "thinking", "elapsed_ms": round((time.monotonic() - started) * 1000.0, 1)})
                    elif ev_name == "reset_delta":
                        raw_parts = []
                        normalizer.reset()
                    elif ev_name == "delta":
                        txt_chunk = apply_secret_scrub(str(payload))
                        if not txt_chunk:
                            continue
                        raw_parts.append(txt_chunk)
                        speech_chunk = normalizer.feed(txt_chunk)
                        job.emit("delta", {"text": txt_chunk, "speech_text": speech_chunk})
                    elif ev_name == "error":
                        if isinstance(payload, dict):
                            return False, saw_thinking_this_pass, str(payload.get("error") or "生成失败")
                        return False, saw_thinking_this_pass, str(payload or "生成失败")
                    elif ev_name == "done":
                        if isinstance(payload, dict) and isinstance(payload.get("kept_citations"), list):
                            latest_citations = [c for c in payload["kept_citations"] if isinstance(c, dict)]
                        return True, saw_thinking_this_pass, ""
                return False, saw_thinking_this_pass, "上游流提前结束"

            runner = _run_agent_pass if mode_info["use_agent"] else _run_single_vault_pass
            ok, saw_think, err_msg = runner(eff_rt)

            if (
                not ok
                and not job.cancel_token.is_cancelled
                and not eff_rt.get("disable_thinking")
                and not retried_no_think
                and (
                    _THINKING_HINT_ERROR in err_msg
                    or ("思考" in err_msg and "正文为空" in err_msg)
                    or (saw_think and not raw_parts)
                )
            ):
                retried_no_think = True
                retry_rt = dict(eff_rt)
                retry_rt["disable_thinking"] = True
                ok, _, err_msg = runner(retry_rt)

            if job.cancel_token.is_cancelled:
                job.cancel(reason=job.cancel_token.cancel_reason or "user")
                return

            if not ok:
                is_timeout = "超时" in err_msg or "timeout" in err_msg.lower()
                job.fail(
                    "TIMEOUT" if is_timeout else "LLM_ERROR",
                    err_msg,
                    "检索或思考超时了，请再试一次。" if is_timeout else "知识库问答暂时出错，请稍后再试。",
                    retryable=True,
                )
                return

            tail_speech = normalizer.flush()
            if tail_speech:
                job.emit("delta", {"text": "", "speech_text": tail_speech})

            answer_md = apply_secret_scrub("".join(raw_parts).strip())
            if not answer_md:
                answer_md = FIXED_NO_HIT_TEXT
            answer_speech = sanitize_for_speech(answer_md, max_chars=speech_max_chars)
            sources = _format_sources(latest_citations)
            no_hit = (not sources) or answer_md.startswith(FIXED_NO_HIT_TEXT)
            grounded = bool(sources) and not no_hit
            elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)

            job.finish({
                "topic": job.topic,
                "requested_mode": job.requested_mode,
                "effective_mode": job.effective_mode,
                "answer_markdown": answer_md,
                "answer_speech": answer_speech,
                "sources": sources,
                "grounded": grounded,
                "no_hit": no_hit,
                "thinking_used": thinking_used,
                "sensitive": session_sensitive,
                "elapsed_ms": elapsed_ms,
            })

            self._sessions.append_turn(
                principal.uid,
                job.session_id,
                {
                    "q": job.question,
                    "a": answer_md,
                    "status": "done",
                    "citations": sources,
                },
                sensitive=session_sensitive,
            )

            telemetry = getattr(self.gateway, "telemetry", None)
            if telemetry is not None:
                telemetry.record({
                    "client": "gateway_ask",
                    "mode": job.effective_mode,
                    "principal_uid": principal.uid,
                    "vault_id": ",".join(job.vault_ids),
                    "tool": "gateway_ask",
                    "query": "" if session_sensitive else job.question,
                    "omit_query": session_sensitive,
                    "elapsed_ms": elapsed_ms,
                    "wiki_count": len(sources),
                    "hit_sources": [s["source"] for s in sources if s.get("source")],
                    "is_error": False,
                    "error_text": "",
                    "client_ip": client_ip,
                })
        except AssistantCancelled:
            job.cancel(reason=job.cancel_token.cancel_reason or "user")
        except Exception as exc:
            if job.cancel_token.is_cancelled:
                job.cancel(reason=job.cancel_token.cancel_reason or "user")
            else:
                job.fail("INTERNAL_ERROR", str(exc) or "问答内部异常", "知识库问答暂时出错，请稍后再试。", retryable=True)
        finally:
            self._inflight_sem.release()
