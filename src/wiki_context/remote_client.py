"""Dedicated REST `/v1/*` client for federated remote vaults with strict A2 sanitization.

Remote vaults are NEVER proxied through `/mcp/<vault_id>` (whose `slim_remote` surface
disables search, returns markdown-only payloads, and historically permitted write tools).
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .assistant import AssistantCancelled, CancelToken
from .net import (
    PinnedHTTPConnection,
    PinnedHTTPSConnection,
    resolve_and_pin_host,
    ssl_context,
    validate_service_base_url,
)
from .telemetry import apply_secret_scrub

REMOTE_PROBE_TTL_SEC = 15.0
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_VISUAL_JSON_BYTES = 6 * 1024 * 1024
MAX_VISUAL_META_HEADER_BYTES = 4096

_STRIP_TOP_LEVEL_MEMORY_KEYS = (
    "memory_hits",
    "standalone_notes",
    "federated_memory_hits",
    "global_memories",
    "memory_covered_concepts",
    "memory_covered",
)

_STRIP_SECTION_HEADING_PREFIXES = (
    "## 附加、",
    "## 附加b、",
    "## operational memory",
    "## cross-project memory",
)

_SECTION3_MEMORY_COVERED_RE = re.compile(
    r"^\s*-\s*💡\s*.*(?:跨项目记忆|cross-project memory)\s*\[M(?:#|\d+)\]",
    re.IGNORECASE,
)


class RemoteHTTPError(RuntimeError):
    """Structured HTTP error raised by `RemoteVaultClient` (never swallows 404)."""

    def __init__(self, status: int, message: str, *, code: str = ""):
        self.status = int(status)
        self.code = str(code or f"HTTP_{status}")
        self.message = str(message or f"HTTP {status}")
        super().__init__(self.message)


def _strip_memory_from_markdown(md: str) -> str:
    if not md:
        return ""
    lines = md.splitlines()
    sections: list[tuple[str, list[str]]] = []
    cur_heading = ""
    cur_lines: list[str] = []
    for line in lines:
        if line.startswith("## "):
            if cur_heading or cur_lines:
                sections.append((cur_heading, cur_lines))
            cur_heading = line
            cur_lines = [line]
        else:
            cur_lines.append(line)
    if cur_heading or cur_lines:
        sections.append((cur_heading, cur_lines))

    kept_parts: list[str] = []
    for heading, sec_lines in sections:
        h_low = heading.strip().lower()
        if h_low and any(h_low.startswith(pfx) for pfx in _STRIP_SECTION_HEADING_PREFIXES):
            continue
        is_section_3 = heading.startswith("## 三、") or heading.startswith("## 3.")
        if is_section_3:
            filtered = [ln for ln in sec_lines if not _SECTION3_MEMORY_COVERED_RE.match(ln)]
            kept_parts.append("\n".join(filtered))
        else:
            kept_parts.append("\n".join(sec_lines))
    cleaned = "\n".join(kept_parts)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def sanitize_remote_context_a2(resp: dict[str, Any], vault_id: str) -> dict[str, Any]:
    """Enforce A2 read-only knowledge-hub boundary on any remote `/v1/context` payload.

    1. Deletes top-level memory broker / fusion JSON keys.
    2. Strips `## 附加、`, `## 附加B、`, `## Operational Memory`, and `## Cross-Project Memory` sections.
    3. Strips Chinese/English `memory_covered` hint lines ONLY inside Section 3 (`## 三、` / `## 3.`),
       leaving Sections 1 and 2 primary-source text completely untouched.
    4. Stamps `errata_pins[*]["vault"] = vault_id` and recomputes `errata_pin_count` / `memory_count`.
    """
    out = dict(resp)
    for k in _STRIP_TOP_LEVEL_MEMORY_KEYS:
        out.pop(k, None)

    if isinstance(out.get("context_markdown"), str):
        out["context_markdown"] = apply_secret_scrub(_strip_memory_from_markdown(out["context_markdown"]))

    unique_pin_ids: set[str] = set()
    for list_key in ("wiki_hits", "primary_hits"):
        raw_hits = out.get(list_key)
        if not isinstance(raw_hits, list):
            continue
        new_hits: list[Any] = []
        for hit in raw_hits:
            if not isinstance(hit, dict):
                new_hits.append(hit)
                continue
            hcopy = dict(hit)
            raw_pins = hcopy.get("errata_pins")
            if isinstance(raw_pins, list):
                stamped_pins: list[dict[str, Any]] = []
                for pin in raw_pins:
                    if not isinstance(pin, dict):
                        continue
                    pcopy = dict(pin)
                    pcopy["vault"] = vault_id
                    pid = str(pcopy.get("id") or pcopy.get("note_id") or pcopy.get("text") or "")
                    if pid:
                        unique_pin_ids.add(pid)
                    stamped_pins.append(pcopy)
                hcopy["errata_pins"] = stamped_pins
            new_hits.append(hcopy)
        out[list_key] = new_hits

    pin_count = len(unique_pin_ids)
    out["errata_pin_count"] = pin_count
    out["memory_count"] = pin_count
    return out


def _read_bounded(resp: http.client.HTTPResponse, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise RemoteHTTPError(413, f"Remote response exceeded {max_bytes} bytes", code="RESPONSE_TOO_LARGE")
        chunks.append(chunk)
    return b"".join(chunks)


def _safe_sig(path: Path) -> tuple[int, int, int]:
    try:
        st = os.lstat(path)
        return (int(st.st_mtime_ns), int(st.st_size), int(st.st_ino))
    except FileNotFoundError:
        return (0, 0, 0)
    except OSError:
        return (-1, -1, -1)


@dataclass(frozen=True)
class RemoteVaultRef:
    """Minimal remote vault binding reference for lock-free ``RemoteVaultClient.inspect_visual()``."""

    vault_id: str
    gateway_url: str
    remote_vault_id: str


_VISUAL_EGRESS_KEYS = ("vault_llm_egress", "llm_egress", "force_omit_query", "sensitive")


def _merge_visual_egress_into_content(content: list[Any], data: dict[str, Any]) -> list[Any]:
    egress_patch = {k: data[k] for k in _VISUAL_EGRESS_KEYS if k in data}
    if not egress_patch:
        return content
    out = [dict(b) if isinstance(b, dict) else b for b in content]
    for blk in out:
        if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
            try:
                parsed = json.loads(str(blk["text"]))
                if isinstance(parsed, dict):
                    merged = dict(parsed)
                    for k, v in egress_patch.items():
                        merged[k] = v
                    blk["text"] = json.dumps(merged, ensure_ascii=False)
                    return out
            except ValueError:
                pass
    out.insert(0, {"type": "text", "text": json.dumps(egress_patch, ensure_ascii=False)})
    return out


class RemoteVaultClient:
    """Thread-safe, bounded-socket REST client reading credentials strictly in-memory."""

    def __init__(
        self,
        config_dir: Path | str,
        *,
        socket_cap: int = 8,
        probe_ttl_sec: float = REMOTE_PROBE_TTL_SEC,
    ):
        self.config_dir = Path(config_dir).expanduser().resolve()
        self._sem = threading.BoundedSemaphore(max(1, int(socket_cap)))
        self._probe_ttl_sec = max(1.0, float(probe_ttl_sec))
        self._cred_lock = threading.Lock()
        self._cred_sig: tuple[int, int, int] | None = None
        self._tokens: dict[str, str] = {}
        self._probe_lock = threading.Lock()
        self._probe_cache: dict[tuple[str, str], tuple[float, dict[str, dict[str, Any]]]] = {}

    def _get_token(self, vault_id: str) -> str:
        rem_p = self.config_dir / "remotes.json"
        sig = _safe_sig(rem_p)
        with self._cred_lock:
            if self._cred_sig == sig:
                return self._tokens.get(vault_id, "")
        tokens: dict[str, str] = {}
        if rem_p.is_file():
            try:
                data = json.loads(rem_p.read_text(encoding="utf-8"))
                creds = data.get("credentials") if isinstance(data, dict) else None
                if isinstance(creds, dict):
                    for vid, row in creds.items():
                        if isinstance(row, dict):
                            tok = str(row.get("token") or "").strip()
                            if tok:
                                tokens[str(vid)] = tok
            except (OSError, ValueError):
                pass
        with self._cred_lock:
            self._cred_sig = sig
            self._tokens = tokens
            return self._tokens.get(vault_id, "")

    def _request_raw(
        self,
        url: str,
        *,
        method: str,
        token: str,
        payload: dict[str, Any] | None = None,
        connect_timeout: float = 3.0,
        read_timeout: float = 10.0,
        max_bytes: int = MAX_JSON_BYTES,
        cancel_token: CancelToken | None = None,
        accept: str = "application/json",
    ) -> tuple[int, dict[str, str], bytes]:
        if cancel_token is not None and cancel_token.is_cancelled:
            raise AssistantCancelled("Request cancelled")
        try:
            validate_service_base_url(url, allow_hosts_env="", allow_insecure_http=True)
            pinned_host, pinned_ip, port = resolve_and_pin_host(url)
        except ValueError as exc:
            raise RemoteHTTPError(400, f"Invalid remote gateway URL: {exc}", code="INVALID_REMOTE_URL") from exc
        parsed = urlparse(url)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": accept,
        }
        if body_bytes is not None:
            headers["Content-Type"] = "application/json"

        if not self._sem.acquire(timeout=max(0.5, connect_timeout)):
            raise RemoteHTTPError(503, "Remote socket concurrency budget exhausted", code="REMOTE_BUSY")
        conn: http.client.HTTPConnection | None = None
        try:
            if parsed.scheme == "https":
                conn = PinnedHTTPSConnection(
                    pinned_host,
                    port,
                    timeout=connect_timeout,
                    context=ssl_context(),
                    pinned_ip=pinned_ip,
                )
            else:
                conn = PinnedHTTPConnection(
                    pinned_host,
                    port,
                    timeout=connect_timeout,
                    pinned_ip=pinned_ip,
                )
            conn.connect()
            if conn.sock is not None:
                if cancel_token is not None:
                    cancel_token.register_socket(conn.sock)
                conn.sock.settimeout(read_timeout)
            conn.request(method, target, body=body_bytes, headers=headers)
            resp = conn.getresponse()
            if 300 <= int(resp.status) < 400:
                raise RemoteHTTPError(502, f"Remote gateway redirect blocked (HTTP {resp.status})", code="REDIRECT_BLOCKED")
            hdrs = {str(k).lower(): str(v) for k, v in resp.getheaders()}
            ct_low = hdrs.get("content-type", "").lower()
            cap = max_bytes
            if ct_low.startswith("image/"):
                cap = min(cap, MAX_IMAGE_BYTES)
            raw = _read_bounded(resp, cap)
            if cancel_token is not None and cancel_token.is_cancelled:
                raise AssistantCancelled("Request cancelled")
            return int(resp.status), hdrs, raw
        except AssistantCancelled:
            raise
        except RemoteHTTPError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            if cancel_token is not None and cancel_token.is_cancelled:
                raise AssistantCancelled("Request cancelled") from exc
            raise RemoteHTTPError(502, f"Remote transport error: {exc}", code="REMOTE_UNREACHABLE") from exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            self._sem.release()

    def _request_json(
        self,
        url: str,
        *,
        method: str,
        token: str,
        payload: dict[str, Any] | None = None,
        connect_timeout: float = 3.0,
        read_timeout: float = 10.0,
        cancel_token: CancelToken | None = None,
    ) -> dict[str, Any]:
        status, _hdrs, raw = self._request_raw(
            url,
            method=method,
            token=token,
            payload=payload,
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
            max_bytes=MAX_JSON_BYTES,
            cancel_token=cancel_token,
            accept="application/json",
        )
        try:
            data = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
        except ValueError as exc:
            raise RemoteHTTPError(status, f"Invalid JSON from remote gateway: {exc}", code="INVALID_REMOTE_JSON") from exc
        if status >= 400:
            err_msg = str(data.get("error") or f"HTTP {status}") if isinstance(data, dict) else f"HTTP {status}"
            err_code = str(data.get("code") or f"HTTP_{status}") if isinstance(data, dict) else f"HTTP_{status}"
            raise RemoteHTTPError(status, err_msg, code=err_code)
        if not isinstance(data, dict):
            raise RemoteHTTPError(502, "Remote gateway returned non-object JSON", code="INVALID_REMOTE_JSON")
        return data

    def probe_vaults(
        self,
        gateway_url: str,
        token: str,
        *,
        force: bool = False,
        cancel_token: CancelToken | None = None,
    ) -> dict[str, dict[str, Any]]:
        base = gateway_url.strip().rstrip("/")
        tok_key = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
        ckey = (base, tok_key)
        now = time.monotonic()
        if not force:
            with self._probe_lock:
                hit = self._probe_cache.get(ckey)
                if hit is not None and (now - hit[0]) < self._probe_ttl_sec:
                    return dict(hit[1])
        data = self._request_json(
            f"{base}/v1/vaults",
            method="GET",
            token=token,
            connect_timeout=3.0,
            read_timeout=4.0,
            cancel_token=cancel_token,
        )
        vmap: dict[str, dict[str, Any]] = {}
        for row in data.get("vaults") or ():
            if isinstance(row, dict) and row.get("id"):
                vmap[str(row["id"])] = dict(row)
        with self._probe_lock:
            self._probe_cache[ckey] = (now, vmap)
        return dict(vmap)

    def probe_vault(self, entry: Any, *, force: bool = False, cancel_token: CancelToken | None = None) -> dict[str, Any] | None:
        tok = self._get_token(entry.vault_id)
        if not entry.gateway_url or not tok:
            return None
        vmap = self.probe_vaults(entry.gateway_url, tok, force=force, cancel_token=cancel_token)
        return vmap.get(entry.remote_vault_id)

    def context(self, entry: Any, payload: dict[str, Any], *, cancel_token: CancelToken | None = None) -> dict[str, Any]:
        tok = self._get_token(entry.vault_id)
        if not entry.gateway_url or not tok:
            return {"error": f"Missing URL or credentials for remote vault '{entry.vault_id}'", "code": "REMOTE_UNAVAILABLE"}
        body = dict(payload)
        body.pop("user", None)
        body.pop("groups", None)
        body["vault"] = entry.remote_vault_id
        body["errata_only"] = True
        try:
            data = self._request_json(
                f"{entry.gateway_url}/v1/context",
                method="POST",
                token=tok,
                payload=body,
                connect_timeout=3.0,
                read_timeout=10.0,
                cancel_token=cancel_token,
            )
        except RemoteHTTPError as exc:
            return {"error": exc.message, "code": exc.code, "status": exc.status}
        return sanitize_remote_context_a2(data, entry.vault_id)

    def search(self, entry: Any, payload: dict[str, Any], *, cancel_token: CancelToken | None = None) -> dict[str, Any]:
        if entry.cached_supports_search is False:
            return {"error": f"Remote vault '{entry.vault_id}' does not support /v1/search", "code": "REMOTE_UNSUPPORTED"}
        tok = self._get_token(entry.vault_id)
        if not entry.gateway_url or not tok:
            return {"error": f"Missing URL or credentials for remote vault '{entry.vault_id}'", "code": "REMOTE_UNAVAILABLE"}
        body = dict(payload)
        body["vault"] = entry.remote_vault_id
        try:
            return self._request_json(
                f"{entry.gateway_url}/v1/search",
                method="POST",
                token=tok,
                payload=body,
                connect_timeout=3.0,
                read_timeout=10.0,
                cancel_token=cancel_token,
            )
        except RemoteHTTPError as exc:
            if exc.status == 404:
                return {"error": f"Remote gateway lacks /v1/search for '{entry.vault_id}'", "code": "REMOTE_UNSUPPORTED"}
            return {"error": exc.message, "code": exc.code, "status": exc.status}

    def read(self, entry: Any, payload: dict[str, Any], *, cancel_token: CancelToken | None = None) -> dict[str, Any]:
        tok = self._get_token(entry.vault_id)
        if not entry.gateway_url or not tok:
            return {"error": f"Missing URL or credentials for remote vault '{entry.vault_id}'", "code": "REMOTE_UNAVAILABLE"}
        body = dict(payload)
        body["vault"] = entry.remote_vault_id
        try:
            return self._request_json(
                f"{entry.gateway_url}/v1/read",
                method="POST",
                token=tok,
                payload=body,
                connect_timeout=3.0,
                read_timeout=10.0,
                cancel_token=cancel_token,
            )
        except RemoteHTTPError as exc:
            return {"error": exc.message, "code": exc.code, "status": exc.status}

    def list(self, entry: Any, payload: dict[str, Any], *, cancel_token: CancelToken | None = None) -> dict[str, Any]:
        tok = self._get_token(entry.vault_id)
        if not entry.gateway_url or not tok:
            return {"error": f"Missing URL or credentials for remote vault '{entry.vault_id}'", "code": "REMOTE_UNAVAILABLE"}
        body = dict(payload)
        body["vault"] = entry.remote_vault_id
        try:
            return self._request_json(
                f"{entry.gateway_url}/v1/list",
                method="POST",
                token=tok,
                payload=body,
                connect_timeout=3.0,
                read_timeout=10.0,
                cancel_token=cancel_token,
            )
        except RemoteHTTPError as exc:
            if exc.status == 404:
                return {"error": f"Remote gateway lacks /v1/list for '{entry.vault_id}'", "code": "REMOTE_UNSUPPORTED"}
            return {"error": exc.message, "code": exc.code, "status": exc.status}

    def inspect_visual(
        self,
        entry: Any,
        payload: dict[str, Any],
        *,
        cancel_token: CancelToken | None = None,
        token_override: str | None = None,
    ) -> tuple[list[dict[str, Any]] | dict[str, Any], bool]:
        tok = (token_override or "").strip() or self._get_token(entry.vault_id)
        if not entry.gateway_url or not tok:
            return {"error": f"Missing URL or credentials for remote vault '{entry.vault_id}'", "code": "REMOTE_UNAVAILABLE"}, True
        body = dict(payload)
        body["vault"] = entry.remote_vault_id
        try:
            status, hdrs, raw = self._request_raw(
                f"{entry.gateway_url}/v1/visual",
                method="POST",
                token=tok,
                payload=body,
                connect_timeout=3.0,
                read_timeout=35.0,
                max_bytes=MAX_VISUAL_JSON_BYTES,
                cancel_token=cancel_token,
                accept="image/*, application/json",
            )
        except RemoteHTTPError as exc:
            if exc.status == 404:
                return {"error": f"Remote gateway lacks /v1/visual for '{entry.vault_id}'", "code": "REMOTE_UNSUPPORTED"}, True
            if exc.status == 429:
                return {"error": exc.message, "code": "VISUAL_BUSY"}, True
            return {"error": exc.message, "code": exc.code, "status": exc.status}, True

        if status == 404:
            return {"error": f"Remote gateway lacks /v1/visual for '{entry.vault_id}'", "code": "REMOTE_UNSUPPORTED"}, True
        if status == 429:
            return {"error": "Remote visual inspection busy", "code": "VISUAL_BUSY"}, True

        ct_low = hdrs.get("content-type", "").split(";", 1)[0].strip().lower()
        if status == 200 and ct_low.startswith("image/"):
            meta_raw = hdrs.get("x-wctx-visual-meta", "{}")
            try:
                meta_obj = json.loads(meta_raw) if meta_raw else {}
            except ValueError:
                meta_obj = {}
            return [
                {"type": "text", "text": json.dumps(meta_obj, ensure_ascii=False)},
                {"type": "image", "data": base64.b64encode(raw).decode("ascii"), "mimeType": ct_low},
            ], False

        try:
            data = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
        except ValueError as exc:
            return {"error": f"Invalid JSON from /v1/visual: {exc}", "code": "INVALID_REMOTE_JSON"}, True
        if status >= 400:
            code = str(data.get("code") or f"HTTP_{status}") if isinstance(data, dict) else f"HTTP_{status}"
            msg = str(data.get("error") or f"HTTP {status}") if isinstance(data, dict) else f"HTTP {status}"
            return {"error": msg, "code": code, "status": status}, True
        if isinstance(data, dict) and isinstance(data.get("content"), list):
            return _merge_visual_egress_into_content(data["content"], data), False
        return data, isinstance(data, dict) and "error" in data
