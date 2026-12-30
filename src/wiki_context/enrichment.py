"""Async visual/OCR enrichment queue, pluggable PageOCRProvider adapters, and scheduler.

Implements Track B PR-2:
- Pluggable ``PageOCRProvider`` protocol with:
  - ``HttpOCRProvider`` (persistent ``POST {ocr_http_url}/v1/parse``, anti-SSRF/DNS-pin,
    circuit breaker, Retry-After handling);
  - ``LocalCPUOCRProvider`` (optional ``rapidocr_onnxruntime`` / ``rapidocr`` backend,
    ``is_remote_egress=False``);
  - ``VLMPageOCRAdapter`` (wraps ``HttpVLMProvider`` with doc/run/RPM caps);
  - ``CmdPageOCRAdapter`` (wraps legacy ``CommandOCRProvider``).
- Unified egress-checked provider resolution honoring ``VaultConfig.load(strict=True)``,
  ``console.json`` corruption fail-closed, ``forbid`` / ``only_local`` / ``sensitive`` /
  ``private_vaults`` / ``allow``.
- Short-lived SQLite WAL queue (``mirrors/.enrich_queue.sqlite``, zero idle open handles).
- Strict acyclic cross-process lock hierarchy:
  ``index/.enrich.lock`` -> ``mirrors/.sync.lock`` -> ``index/.build.lock``.
- Two-phase worker (Phase A fenced splice commit, Phase B debounced full rebuild) and
  manifest-only orphan-``pending`` self-healing reconcile.
- ``EnrichmentScheduler`` (one daemon thread per ``ConsoleState``).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Protocol
from urllib.parse import urlparse, urlunparse

from .config import (
    DEFAULT_ENRICH_PROFILE,
    VALID_ENRICH_PROFILES,
    VaultConfig,
    assert_vault_llm_allowed,
)
from .extract import _effective_chars, _mime_for_ext
from .gateway import resolve_vault_llm_egress
from .memory import is_vault_private, load_privacy_policy
from .net import build_safe_opener, is_local_llm_url, ssl_context, validate_service_base_url
from .policy import OCR_CONVERTERS, effective_mirror_max_bytes
from .state_lock import atomic_write_text, file_lock, resolve_external_tool
from .telemetry import apply_secret_scrub
from .time_utils import iso_shanghai

EngineName = Literal["http-ocr", "local-cpu", "vlm-caption", "cmd-ocr"]

ENRICH_QUEUE_FILENAME = ".enrich_queue.sqlite"
ENRICH_LOCK_FILENAME = ".enrich.lock"
REDACTION_ALLOW_ENRICH_STATES = frozenset({"idle", "complete", "pending_cleanup"})
BACKOFF_SCHEDULE_SEC = (15.0, 60.0, 300.0)
MAX_ENRICH_ATTEMPTS = 3
DEFAULT_LEASE_TTL_SEC = 180.0
DEFAULT_DEBOUNCE_SEC = 30.0
MAX_SIDECAR_BYTES = 16 * 1024 * 1024

RETRYABLE_ERROR_CODES = frozenset({"timeout", "http_429", "http_5xx"})
TERMINAL_ERROR_CODES = frozenset({
    "egress_blocked",
    "ssrf_blocked",
    "redirect_blocked",
    "http_400",
    "http_413",
    "size_limit",
})

_SENTINEL_TAG_RE = re.compile(r"<!--\s*wctx-(?:page|asset):[^\n]*?-->")
_CONVERTER_BY_ENGINE: dict[str, str] = {
    "http-ocr": "native-pdf+http-ocr",
    "local-cpu": "native-pdf+local-cpu",
    "vlm-caption": "native-pdf+vlm",
    "cmd-ocr": "native-pdf+cmd-ocr",
}


def _canonical_url_no_creds(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    p = urlparse(raw)
    host = p.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{p.port}" if p.port else host
    return urlunparse((p.scheme.lower(), netloc.lower(), p.path.rstrip("/"), "", "", ""))


def _parse_retry_after(header_val: str | None) -> float:
    raw = str(header_val or "").strip()
    if not raw:
        return 0.0
    try:
        return max(0.0, min(3600.0, float(raw)))
    except ValueError:
        return 0.0


def _sanitize_ocr_fragment(text: str, *, min_heading_level: int = 3) -> str:
    cleaned = _SENTINEL_TAG_RE.sub("", str(text or "")).strip()
    if not cleaned:
        return ""
    out_lines: list[str] = []
    for ln in cleaned.splitlines():
        hm = re.match(r"^(#{1,6})(\s+.+)$", ln)
        if hm:
            new_lvl = min(6, max(min_heading_level, len(hm.group(1)) + 1))
            out_lines.append("#" * new_lvl + hm.group(2))
        else:
            out_lines.append(ln)
    return "\n".join(out_lines).strip()


def _render_pdf_pages_temp(
    pdf_path: Path,
    temp_dir: Path,
    pages_0based: list[int],
) -> dict[int, Path]:
    """Render requested 0-based PDF pages into `temp_dir` in batches <= 8."""
    pdftoppm = resolve_external_tool("pdftoppm")
    if not pdftoppm or not pages_0based:
        return {}
    out: dict[int, Path] = {}
    unique_pages = sorted({int(p) for p in pages_0based if int(p) >= 0})
    for b_start in range(0, len(unique_pages), 8):
        batch = unique_pages[b_start : b_start + 8]
        for p0 in batch:
            pno = p0 + 1
            out_stem = temp_dir / f"page-{pno:03d}"
            try:
                proc = subprocess.run(
                    [
                        pdftoppm,
                        "-png",
                        "-r",
                        "144",
                        "-singlefile",
                        "-f",
                        str(pno),
                        "-l",
                        str(pno),
                        str(pdf_path),
                        str(out_stem),
                    ],
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            png_file = temp_dir / f"page-{pno:03d}.png"
            if proc.returncode == 0 and png_file.is_file():
                out[p0] = png_file
    return out


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}


@dataclass(frozen=True)
class OCRPageResult:
    page_num: int  # 0-based
    markdown: str
    engine: EngineName
    usable: bool
    warnings: list[str] = field(default_factory=list)
    error_code: str = ""
    retry_after_sec: float = 0.0


class PageOCRProvider(Protocol):
    name: str
    is_remote_egress: bool

    def engine_signature(self) -> str: ...

    def extract_pages(
        self,
        pdf_or_img: Path,
        pages: list[int],
        *,
        cancel_event: threading.Event | None = None,
    ) -> list[OCRPageResult]: ...


class HttpOCRProvider:
    """Persistent HTTP OCR adapter (`POST {base_url}/v1/parse`) with SSRF pinning & circuit breaker."""

    name: str = "http-ocr"
    is_remote_egress: bool = True

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str = "",
        batch_size: int = 6,
        timeout_sec: float = 120.0,
        require_loopback: bool = False,
        breaker_threshold: int = 5,
        breaker_cooldown_sec: float = 60.0,
    ) -> None:
        self.base_url = validate_service_base_url(
            base_url,
            allow_hosts_env="WCTX_ALLOWED_OCR_HOSTS",
            allow_insecure_lan_http=True,
            allow_insecure_http=False,
        )
        self.api_key = (api_key or "").strip()
        self.batch_size = max(1, min(8, int(batch_size or 6)))
        self.timeout_sec = max(1.0, float(timeout_sec or 120.0))
        self.require_loopback = bool(require_loopback)
        self._breaker_threshold = max(1, int(breaker_threshold or 5))
        self._breaker_cooldown_sec = max(1.0, float(breaker_cooldown_sec or 60.0))
        self._cb_lock = threading.Lock()
        self._consecutive_failures = 0
        self._open_until = 0.0

    def engine_signature(self) -> str:
        payload = ("http-ocr", _canonical_url_no_creds(self.base_url), "v1")
        return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]

    def _is_circuit_open(self) -> float:
        with self._cb_lock:
            now = time.monotonic()
            if now < self._open_until:
                return self._open_until - now
            return 0.0

    def _record_success(self) -> None:
        with self._cb_lock:
            self._consecutive_failures = 0
            self._open_until = 0.0

    def _record_failure(self) -> None:
        with self._cb_lock:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self._breaker_threshold:
                self._open_until = time.monotonic() + self._breaker_cooldown_sec

    def _fail_batch(
        self,
        pages: list[int],
        error_code: str,
        warning: str,
        *,
        retry_after_sec: float = 0.0,
    ) -> list[OCRPageResult]:
        clean_warn = apply_secret_scrub(str(warning))[:240]
        return [
            OCRPageResult(
                page_num=int(p),
                markdown="",
                engine="http-ocr",
                usable=False,
                warnings=[clean_warn] if clean_warn else [],
                error_code=error_code,
                retry_after_sec=retry_after_sec,
            )
            for p in pages
        ]

    def extract_pages(
        self,
        pdf_or_img: Path,
        pages: list[int],
        *,
        cancel_event: threading.Event | None = None,
    ) -> list[OCRPageResult]:
        req_pages = sorted({int(p) for p in pages if int(p) >= 0}) or [0]
        results: list[OCRPageResult] = []
        try:
            raw_bytes = pdf_or_img.read_bytes()
        except OSError as exc:
            return self._fail_batch(req_pages, "empty", f"read_error:{exc}")

        mime = _mime_for_ext(pdf_or_img.suffix)
        endpoint = f"{self.base_url}/v1/parse"
        scheme = (urlparse(endpoint).scheme or "").lower()

        for b_start in range(0, len(req_pages), self.batch_size):
            batch = req_pages[b_start : b_start + self.batch_size]
            if cancel_event is not None and cancel_event.is_set():
                results.extend(self._fail_batch(batch, "timeout", "cancelled"))
                break
            rem_open = self._is_circuit_open()
            if rem_open > 0:
                results.extend(
                    self._fail_batch(
                        batch,
                        "http_5xx",
                        f"circuit_open:{rem_open:.1f}s",
                        retry_after_sec=min(rem_open, 60.0),
                    )
                )
                continue

            try:
                validate_service_base_url(
                    endpoint,
                    allow_hosts_env="WCTX_ALLOWED_OCR_HOSTS",
                    allow_insecure_lan_http=True,
                    allow_insecure_http=False,
                )
                opener, _pinned_ip = build_safe_opener(
                    endpoint,
                    require_loopback=self.require_loopback,
                    require_private_or_loopback=(scheme == "http"),
                    ssl_ctx=ssl_context(),
                )
            except ValueError as exc:
                results.extend(self._fail_batch(batch, "ssrf_blocked", str(exc)))
                continue

            body_bytes = json.dumps({
                "filename": pdf_or_img.name,
                "mime": mime,
                "pages": [p + 1 for p in batch],
                "data_b64": base64.b64encode(raw_bytes).decode("ascii"),
            }).encode("utf-8")
            headers = {"Content-Type": "application/json", "Accept": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            req = urllib.request.Request(endpoint, data=body_bytes, headers=headers, method="POST")

            try:
                with opener.open(req, timeout=self.timeout_sec) as resp:
                    raw_resp = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw_resp) if raw_resp.strip() else {}
                self._record_success()
            except urllib.error.HTTPError as exc:
                code = int(exc.code)
                retry_after = _parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
                try:
                    exc.close()
                except Exception:
                    pass
                if code == 429:
                    results.extend(self._fail_batch(batch, "http_429", f"HTTP 429", retry_after_sec=retry_after))
                elif code >= 500:
                    self._record_failure()
                    results.extend(self._fail_batch(batch, "http_5xx", f"HTTP {code}", retry_after_sec=retry_after))
                elif code in {400, 404, 422}:
                    results.extend(self._fail_batch(batch, "http_400", f"HTTP {code}"))
                elif code == 413:
                    results.extend(self._fail_batch(batch, "http_413", f"HTTP {code}"))
                elif 300 <= code < 400:
                    results.extend(self._fail_batch(batch, "redirect_blocked", f"HTTP {code}"))
                else:
                    results.extend(self._fail_batch(batch, "http_400", f"HTTP {code}"))
                continue
            except TimeoutError as exc:
                self._record_failure()
                results.extend(self._fail_batch(batch, "timeout", str(exc)))
                continue
            except RuntimeError as exc:
                msg = str(exc)
                if "redirect" in msg.lower():
                    results.extend(self._fail_batch(batch, "redirect_blocked", msg))
                else:
                    self._record_failure()
                    results.extend(self._fail_batch(batch, "http_5xx", msg))
                continue
            except (urllib.error.URLError, OSError) as exc:
                reason = getattr(exc, "reason", exc)
                if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
                    self._record_failure()
                    results.extend(self._fail_batch(batch, "timeout", str(reason)))
                elif "redirect" in str(reason).lower():
                    results.extend(self._fail_batch(batch, "redirect_blocked", str(reason)))
                else:
                    self._record_failure()
                    results.extend(self._fail_batch(batch, "http_5xx", str(reason)))
                continue
            except ValueError as exc:
                results.extend(self._fail_batch(batch, "empty", f"invalid_json:{exc}"))
                continue

            by_page: dict[int, str] = {}
            if isinstance(parsed, dict) and isinstance(parsed.get("pages"), list):
                for item in parsed["pages"]:
                    if not isinstance(item, dict):
                        continue
                    md = str(item.get("markdown") or item.get("text") or "").strip()
                    if "page_num" in item and item.get("page_num") is not None:
                        try:
                            by_page[int(item["page_num"])] = md
                        except (TypeError, ValueError):
                            pass
                    elif "page" in item and item.get("page") is not None:
                        try:
                            by_page[max(0, int(item["page"]) - 1)] = md
                        except (TypeError, ValueError):
                            pass
            elif isinstance(parsed, dict) and isinstance(parsed.get("markdown"), str) and len(batch) == 1:
                by_page[batch[0]] = parsed["markdown"].strip()

            for p0 in batch:
                md = by_page.get(p0, "")
                if md:
                    results.append(OCRPageResult(page_num=p0, markdown=md, engine="http-ocr", usable=True))
                else:
                    results.append(
                        OCRPageResult(
                            page_num=p0,
                            markdown="",
                            engine="http-ocr",
                            usable=False,
                            warnings=["empty_ocr_page"],
                            error_code="empty",
                        )
                    )
        return results


class LocalCPUOCRProvider:
    """Optional offline in-process CPU OCR (`rapidocr_onnxruntime` / `rapidocr` / macOS Vision)."""

    name: str = "local-cpu"
    is_remote_egress: bool = False

    def __init__(self) -> None:
        self._engine: Any = None
        self._backend: str = ""
        self._init_lock = threading.Lock()
        self._probed = False

    def _detect_backend(self) -> str:
        if self._probed:
            return self._backend
        with self._init_lock:
            if self._probed:
                return self._backend
            self._probed = True
            for mod_name in ("rapidocr_onnxruntime", "rapidocr"):
                try:
                    mod = __import__(mod_name)
                    cls = getattr(mod, "RapidOCR", None)
                    if cls is not None:
                        self._backend = mod_name
                        return self._backend
                except Exception:
                    continue
            self._backend = ""
            return ""

    def is_available(self) -> bool:
        return bool(self._detect_backend())

    def engine_signature(self) -> str:
        backend = self._detect_backend() or "unavailable"
        payload = ("local-cpu", backend, "v1")
        return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]

    def _ensure_engine(self) -> Any:
        if self._engine is not None:
            return self._engine
        backend = self._detect_backend()
        if not backend:
            return None
        with self._init_lock:
            if self._engine is not None:
                return self._engine
            mod = __import__(backend)
            cls = getattr(mod, "RapidOCR", None)
            if cls is not None:
                self._engine = cls()
        return self._engine

    def _run_image(self, image_path: Path) -> str:
        eng = self._ensure_engine()
        if eng is None:
            return ""
        res = eng(str(image_path))
        if isinstance(res, tuple):
            res = res[0]
        if not res:
            return ""
        lines: list[str] = []
        for item in res:
            if isinstance(item, (list, tuple)) and len(item) >= 2 and isinstance(item[1], str):
                txt = item[1].strip()
                if txt:
                    lines.append(txt)
            elif isinstance(item, str) and item.strip():
                lines.append(item.strip())
        return "\n".join(lines).strip()

    def extract_pages(
        self,
        pdf_or_img: Path,
        pages: list[int],
        *,
        cancel_event: threading.Event | None = None,
    ) -> list[OCRPageResult]:
        req_pages = sorted({int(p) for p in pages if int(p) >= 0}) or [0]
        if not self.is_available():
            return [
                OCRPageResult(
                    page_num=p,
                    markdown="",
                    engine="local-cpu",
                    usable=False,
                    warnings=["local_cpu_ocr_unavailable"],
                    error_code="empty",
                )
                for p in req_pages
            ]
        results: list[OCRPageResult] = []
        if pdf_or_img.suffix.lower() != ".pdf":
            try:
                txt = self._run_image(pdf_or_img)
            except Exception as exc:
                return [
                    OCRPageResult(
                        page_num=req_pages[0],
                        markdown="",
                        engine="local-cpu",
                        usable=False,
                        warnings=[str(exc)[:200]],
                        error_code="empty",
                    )
                ]
            return [
                OCRPageResult(
                    page_num=req_pages[0],
                    markdown=txt,
                    engine="local-cpu",
                    usable=bool(txt),
                    error_code="" if txt else "empty",
                )
            ]

        with tempfile.TemporaryDirectory(prefix="wctx-localcpu-") as td:
            rendered = _render_pdf_pages_temp(pdf_or_img, Path(td), req_pages)
            for p0 in req_pages:
                if cancel_event is not None and cancel_event.is_set():
                    results.append(
                        OCRPageResult(
                            page_num=p0,
                            markdown="",
                            engine="local-cpu",
                            usable=False,
                            warnings=["cancelled"],
                            error_code="timeout",
                        )
                    )
                    continue
                img_p = rendered.get(p0)
                if img_p is None:
                    results.append(
                        OCRPageResult(
                            page_num=p0,
                            markdown="",
                            engine="local-cpu",
                            usable=False,
                            warnings=["render_failed"],
                            error_code="empty",
                        )
                    )
                    continue
                try:
                    txt = self._run_image(img_p)
                except Exception as exc:
                    results.append(
                        OCRPageResult(
                            page_num=p0,
                            markdown="",
                            engine="local-cpu",
                            usable=False,
                            warnings=[str(exc)[:200]],
                            error_code="empty",
                        )
                    )
                    continue
                results.append(
                    OCRPageResult(
                        page_num=p0,
                        markdown=txt,
                        engine="local-cpu",
                        usable=bool(txt),
                        error_code="" if txt else "empty",
                    )
                )
        return results


class VLMPageOCRAdapter:
    """Wraps `HttpVLMProvider` with per-doc, per-run, and RPM caps."""

    name: str = "vlm-caption"
    is_remote_egress: bool = True

    def __init__(
        self,
        vlm_provider: Any,
        *,
        max_pages_per_doc: int = 50,
        max_pages_per_run: int = 200,
        max_rpm: int = 30,
    ) -> None:
        self.vlm_provider = vlm_provider
        self.max_pages_per_doc = max(1, int(max_pages_per_doc or 50))
        self.max_pages_per_run = max(1, int(max_pages_per_run or 200))
        self.max_rpm = max(1, int(max_rpm or 30))
        self._rate_lock = threading.Lock()
        self._call_times: list[float] = []
        self._run_used = 0

    def engine_signature(self) -> str:
        base = _canonical_url_no_creds(str(getattr(self.vlm_provider, "base_url", "") or ""))
        model = str(getattr(self.vlm_provider, "model", "") or "")
        proto = str(getattr(self.vlm_provider, "protocol", "openai") or "openai")
        payload = ("vlm-caption", base, model, proto, "v1")
        return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]

    def _acquire_rate_slot(self, cancel_event: threading.Event | None) -> bool:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return False
            with self._rate_lock:
                if self._run_used >= self.max_pages_per_run:
                    return False
                now = time.monotonic()
                cutoff = now - 60.0
                self._call_times = [t for t in self._call_times if t > cutoff]
                if len(self._call_times) < self.max_rpm:
                    self._call_times.append(now)
                    self._run_used += 1
                    return True
                wait_s = min(1.0, max(0.05, self._call_times[0] + 60.0 - now))
            time.sleep(wait_s)

    def _map_vlm_error(self) -> tuple[str, str]:
        last_err = apply_secret_scrub(str(getattr(self.vlm_provider, "last_error", "") or ""))[:200]
        low = last_err.lower()
        if "size_limit" in low:
            return "size_limit", last_err
        if "redirect" in low:
            return "redirect_blocked", last_err
        if "ssrf" in low or "disallowed" in low or "non-loopback" in low:
            return "ssrf_blocked", last_err
        if "429" in low:
            return "http_429", last_err
        if "timeout" in low or "timed out" in low:
            return "timeout", last_err
        if any(tok in low for tok in ("http error 5", " 500", " 502", " 503", " 504")):
            return "http_5xx", last_err
        return "empty", last_err

    def extract_pages(
        self,
        pdf_or_img: Path,
        pages: list[int],
        *,
        cancel_event: threading.Event | None = None,
    ) -> list[OCRPageResult]:
        req_pages = sorted({int(p) for p in pages if int(p) >= 0}) or [0]
        doc_pages = req_pages[: self.max_pages_per_doc]
        results: list[OCRPageResult] = []
        if pdf_or_img.suffix.lower() != ".pdf":
            if not self._acquire_rate_slot(cancel_event):
                return [
                    OCRPageResult(
                        page_num=req_pages[0],
                        markdown="",
                        engine="vlm-caption",
                        usable=False,
                        warnings=["vlm_rate_or_run_cap"],
                        error_code="http_429",
                        retry_after_sec=15.0,
                    )
                ]
            cap = str(self.vlm_provider.caption_image(pdf_or_img) or "").strip()
            if cap:
                return [OCRPageResult(page_num=req_pages[0], markdown=cap, engine="vlm-caption", usable=True)]
            ecode, warn = self._map_vlm_error()
            return [
                OCRPageResult(
                    page_num=req_pages[0],
                    markdown="",
                    engine="vlm-caption",
                    usable=False,
                    warnings=[warn] if warn else [],
                    error_code=ecode,
                )
            ]

        with tempfile.TemporaryDirectory(prefix="wctx-vlmq-") as td:
            rendered = _render_pdf_pages_temp(pdf_or_img, Path(td), doc_pages)
            for p0 in doc_pages:
                if not self._acquire_rate_slot(cancel_event):
                    results.append(
                        OCRPageResult(
                            page_num=p0,
                            markdown="",
                            engine="vlm-caption",
                            usable=False,
                            warnings=["vlm_rate_or_run_cap"],
                            error_code="http_429",
                            retry_after_sec=15.0,
                        )
                    )
                    continue
                img_p = rendered.get(p0)
                if img_p is None:
                    results.append(
                        OCRPageResult(
                            page_num=p0,
                            markdown="",
                            engine="vlm-caption",
                            usable=False,
                            warnings=["render_failed"],
                            error_code="empty",
                        )
                    )
                    continue
                cap = str(self.vlm_provider.caption_image(img_p) or "").strip()
                if cap:
                    results.append(OCRPageResult(page_num=p0, markdown=cap, engine="vlm-caption", usable=True))
                else:
                    ecode, warn = self._map_vlm_error()
                    results.append(
                        OCRPageResult(
                            page_num=p0,
                            markdown="",
                            engine="vlm-caption",
                            usable=False,
                            warnings=[warn] if warn else [],
                            error_code=ecode,
                        )
                    )
        return results


class CmdPageOCRAdapter:
    """Wraps legacy `CommandOCRProvider` with `page_num=0` warning."""

    name: str = "cmd-ocr"
    is_remote_egress: bool = True

    def __init__(self, command_provider: Any) -> None:
        self.command_provider = command_provider

    def engine_signature(self) -> str:
        tmpl = str(getattr(self.command_provider, "command_template", "") or "")
        cmd_hash = hashlib.sha256(tmpl.encode("utf-8")).hexdigest()[:16]
        return hashlib.sha256(f"cmd-ocr:{cmd_hash}:v1".encode("utf-8")).hexdigest()[:16]

    def extract_pages(
        self,
        pdf_or_img: Path,
        pages: list[int],
        *,
        cancel_event: threading.Event | None = None,
    ) -> list[OCRPageResult]:
        req_pages = sorted({int(p) for p in pages if int(p) >= 0}) or [0]
        warnings_base: list[str] = []
        if pdf_or_img.suffix.lower() == ".pdf" and len(req_pages) > 1:
            warnings_base.append("cmd-ocr legacy adapter emits single combined text at page_num=0")
        doc = self.command_provider.extract(pdf_or_img)
        if getattr(doc, "usable", False) and str(getattr(doc, "markdown", "") or "").strip():
            return [
                OCRPageResult(
                    page_num=req_pages[0],
                    markdown=str(doc.markdown).strip(),
                    engine="cmd-ocr",
                    usable=True,
                    warnings=warnings_base + list(getattr(doc, "warnings", []) or []),
                )
            ]
        return [
            OCRPageResult(
                page_num=req_pages[0],
                markdown="",
                engine="cmd-ocr",
                usable=False,
                warnings=warnings_base + list(getattr(doc, "warnings", []) or []),
                error_code="empty",
            )
        ]


@dataclass
class ResolvedEnrichmentProviders:
    profile: str
    engine_sig: str
    eff_egress: str
    restricted_vault: bool
    http_ocr: HttpOCRProvider | None = None
    local_cpu: LocalCPUOCRProvider | None = None
    vlm_adapter: VLMPageOCRAdapter | None = None
    cmd_adapter: CmdPageOCRAdapter | None = None
    warnings: list[str] = field(default_factory=list)
    config_error: str = ""

    def select_provider(self, *, is_anomaly: bool = False, prefer_local: bool = False) -> PageOCRProvider | None:
        if self.profile == "skeleton_only":
            if self.local_cpu is not None and self.local_cpu.is_available():
                return self.local_cpu
            return None
        if self.profile == "tiered_http":
            if prefer_local and not is_anomaly and self.local_cpu is not None and self.local_cpu.is_available():
                return self.local_cpu
            if is_anomaly and self.http_ocr is not None:
                return self.http_ocr
            if not is_anomaly and self.local_cpu is not None and self.local_cpu.is_available():
                return self.local_cpu
            if self.http_ocr is not None:
                return self.http_ocr
            if self.vlm_adapter is not None:
                return self.vlm_adapter
            return self.cmd_adapter
        # Default: vlm_guarded
        if self.vlm_adapter is not None:
            return self.vlm_adapter
        if self.http_ocr is not None:
            return self.http_ocr
        if self.local_cpu is not None and self.local_cpu.is_available():
            return self.local_cpu
        return self.cmd_adapter

    def has_any_provider(self) -> bool:
        return self.select_provider(is_anomaly=False) is not None or self.select_provider(is_anomaly=True) is not None


def _compute_active_engine_sig(
    profile: str,
    http_ocr: HttpOCRProvider | None,
    local_cpu: LocalCPUOCRProvider | None,
    vlm_adapter: VLMPageOCRAdapter | None,
    cmd_adapter: CmdPageOCRAdapter | None,
) -> str:
    parts: list[str] = [profile]
    if profile == "skeleton_only":
        parts.append(local_cpu.engine_signature() if (local_cpu and local_cpu.is_available()) else "none")
    elif profile == "tiered_http":
        parts.append(f"http:{http_ocr.engine_signature() if http_ocr else 'none'}")
        parts.append(f"cpu:{local_cpu.engine_signature() if (local_cpu and local_cpu.is_available()) else 'none'}")
        parts.append(f"vlm:{vlm_adapter.engine_signature() if vlm_adapter else 'none'}")
    else:
        parts.append(f"vlm:{vlm_adapter.engine_signature() if vlm_adapter else 'none'}")
        parts.append(f"http:{http_ocr.engine_signature() if http_ocr else 'none'}")
        parts.append(f"cpu:{local_cpu.engine_signature() if (local_cpu and local_cpu.is_available()) else 'none'}")
        parts.append(f"cmd:{cmd_adapter.engine_signature() if cmd_adapter else 'none'}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def resolve_vault_enrichment_providers(
    cfg: VaultConfig,
    *,
    vault_id: str = "",
    config_dir: Path | str | None = None,
    enrich_profile: str | None = None,
    vlm_provider: Any = None,
    ocr_provider: Any = None,
    ocr_cmd: str | None = None,
    ocr_http_url: str | None = None,
    local_cpu_provider: LocalCPUOCRProvider | None = None,
    max_vlm_pages_per_doc: int = 50,
    max_vlm_pages_per_run: int = 200,
    max_vlm_rpm: int = 30,
) -> ResolvedEnrichmentProviders:
    """Resolve active OCR/VLM providers strictly enforcing the unified egress matrix."""
    from .sync import CommandOCRProvider, ConsoleProviderResolution, HttpVLMProvider, _reverse_lookup_vault_id

    raw_prof = (enrich_profile or getattr(cfg, "enrich_profile", "") or DEFAULT_ENRICH_PROFILE).strip().lower()
    profile = raw_prof if raw_prof in VALID_ENRICH_PROFILES else DEFAULT_ENRICH_PROFILE
    warnings: list[str] = []

    eff_vid = (vault_id or "").strip() or _reverse_lookup_vault_id(cfg.root, config_dir)
    console_res = ConsoleProviderResolution(vlm=None, ocr_cmd="", ocr_http_url="", has_console_llm_cfg=False)
    if config_dir is not None:
        console_res = HttpVLMProvider.resolve_from_console_config_detailed(config_dir)
        if console_res.config_error:
            warnings.append(console_res.config_error)

    privacy_unreadable = False
    try:
        load_privacy_policy(config_dir=config_dir, strict=True)
    except (OSError, ValueError):
        privacy_unreadable = True
        if "config_unreadable_egress_blocked" not in warnings:
            warnings.append("config_unreadable_egress_blocked")

    eff_egress = resolve_vault_llm_egress(cfg.llm_egress, vault_sensitive=bool(cfg.sensitive))
    priv_by_policy = bool(
        is_vault_private(eff_vid, config_dir=config_dir, vault_path=str(cfg.root), fail_closed=True)
    )
    restricted_vault = bool(eff_egress == "only_local" or bool(cfg.sensitive) or priv_by_policy)
    allow_env_fallbacks = (
        not console_res.config_error
        and not privacy_unreadable
        and not console_res.has_console_llm_cfg
        and eff_egress != "forbid"
        and not restricted_vault
    )

    local_cpu = local_cpu_provider if local_cpu_provider is not None else LocalCPUOCRProvider()
    http_ocr: HttpOCRProvider | None = None
    vlm_adapter: VLMPageOCRAdapter | None = None
    cmd_adapter: CmdPageOCRAdapter | None = None

    if console_res.config_error or privacy_unreadable or eff_egress == "forbid":
        if vlm_provider is not None or console_res.vlm is not None:
            warnings.append("egress_blocked:vlm")
        if ocr_http_url or console_res.ocr_http_url:
            warnings.append("egress_blocked:http-ocr")
        if ocr_cmd or console_res.ocr_cmd:
            warnings.append("egress_blocked:cmd-ocr")
    elif restricted_vault:
        cand_vlm = vlm_provider if vlm_provider is not None else console_res.vlm
        if cand_vlm is not None:
            cand_base = str(getattr(cand_vlm, "base_url", "") or "").strip()
            if cand_base and is_local_llm_url(cand_base):
                if isinstance(cand_vlm, HttpVLMProvider):
                    cand_vlm.require_loopback = True
                vlm_adapter = VLMPageOCRAdapter(
                    cand_vlm,
                    max_pages_per_doc=max_vlm_pages_per_doc,
                    max_pages_per_run=max_vlm_pages_per_run,
                    max_rpm=max_vlm_rpm,
                )
            else:
                warnings.append("egress_blocked:vlm")
        cand_http_url = (ocr_http_url or console_res.ocr_http_url or "").strip().rstrip("/")
        if cand_http_url:
            if is_local_llm_url(cand_http_url):
                try:
                    http_ocr = HttpOCRProvider(cand_http_url, require_loopback=True)
                except ValueError:
                    warnings.append("ssrf_blocked:http-ocr")
            else:
                warnings.append("egress_blocked:http-ocr")
        if ocr_cmd or console_res.ocr_cmd:
            warnings.append("egress_blocked:cmd-ocr")
    else:
        cand_vlm = (
            vlm_provider
            if vlm_provider is not None
            else (console_res.vlm if console_res.vlm is not None else (HttpVLMProvider.from_env() if allow_env_fallbacks else None))
        )
        if cand_vlm is not None:
            cand_base = str(getattr(cand_vlm, "base_url", "") or "").strip()
            if cand_base:
                try:
                    assert_vault_llm_allowed(cfg, cand_base, vault_id=eff_vid, config_dir=config_dir)
                    vlm_adapter = VLMPageOCRAdapter(
                        cand_vlm,
                        max_pages_per_doc=max_vlm_pages_per_doc,
                        max_pages_per_run=max_vlm_pages_per_run,
                        max_rpm=max_vlm_rpm,
                    )
                except PermissionError:
                    warnings.append("egress_blocked:vlm")
            else:
                vlm_adapter = VLMPageOCRAdapter(
                    cand_vlm,
                    max_pages_per_doc=max_vlm_pages_per_doc,
                    max_pages_per_run=max_vlm_pages_per_run,
                    max_rpm=max_vlm_rpm,
                )

        env_ocr_http = os.environ.get("WCTX_OCR_HTTP_URL", "").strip() if allow_env_fallbacks else ""
        cand_http_url = (ocr_http_url or console_res.ocr_http_url or env_ocr_http).strip().rstrip("/")
        if cand_http_url:
            try:
                assert_vault_llm_allowed(cfg, cand_http_url, vault_id=eff_vid, config_dir=config_dir)
                http_ocr = HttpOCRProvider(cand_http_url, require_loopback=False)
            except PermissionError:
                warnings.append("egress_blocked:http-ocr")
            except ValueError:
                warnings.append("ssrf_blocked:http-ocr")

        cand_cmd = (
            ocr_cmd
            or console_res.ocr_cmd
            or (os.environ.get("WCTX_OCR_CMD") if allow_env_fallbacks else "")
            or ""
        ).strip()
        if ocr_provider is not None and not getattr(ocr_provider, "is_remote_egress", True):
            if isinstance(ocr_provider, LocalCPUOCRProvider):
                local_cpu = ocr_provider
        elif isinstance(ocr_provider, HttpOCRProvider):
            try:
                assert_vault_llm_allowed(cfg, ocr_provider.base_url, vault_id=eff_vid, config_dir=config_dir)
                http_ocr = ocr_provider
            except PermissionError:
                warnings.append("egress_blocked:http-ocr")
        elif cand_cmd:
            cmd_adapter = CmdPageOCRAdapter(CommandOCRProvider(cand_cmd, method_name="cmd-ocr"))

    # Allow explicitly injected non-remote provider even under forbid/restricted
    if ocr_provider is not None and not getattr(ocr_provider, "is_remote_egress", True):
        if isinstance(ocr_provider, LocalCPUOCRProvider):
            local_cpu = ocr_provider

    sig = _compute_active_engine_sig(profile, http_ocr, local_cpu, vlm_adapter, cmd_adapter)
    return ResolvedEnrichmentProviders(
        profile=profile,
        engine_sig=sig,
        eff_egress=eff_egress,
        restricted_vault=restricted_vault,
        http_ocr=http_ocr,
        local_cpu=local_cpu,
        vlm_adapter=vlm_adapter,
        cmd_adapter=cmd_adapter,
        warnings=list(dict.fromkeys(warnings)),
        config_error=console_res.config_error or ("config_unreadable_egress_blocked" if privacy_unreadable else ""),
    )


class EnrichmentQueue:
    """Short-lived SQLite WAL queue stored at ``mirrors/.enrich_queue.sqlite``."""

    def __init__(self, mirrors_root: Path) -> None:
        self.mirrors_root = Path(mirrors_root)
        self.db_path = self.mirrors_root / ENRICH_QUEUE_FILENAME

    def _connect(self, *, init_schema: bool = True) -> sqlite3.Connection:
        self.mirrors_root.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        if init_schema:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS vault_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    vault_rel TEXT NOT NULL,
                    source_hash TEXT NOT NULL,
                    page_no INTEGER NOT NULL,
                    enrich_profile TEXT NOT NULL,
                    engine_sig TEXT NOT NULL,
                    job_gen INTEGER NOT NULL DEFAULT 1,
                    redaction_epoch INTEGER NOT NULL DEFAULT 0,
                    engine TEXT NOT NULL DEFAULT '',
                    tier TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    lease_owner TEXT NOT NULL DEFAULT '',
                    lease_token TEXT NOT NULL DEFAULT '',
                    lease_until REAL NOT NULL DEFAULT 0,
                    next_retry_at REAL NOT NULL DEFAULT 0,
                    payload_md TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (vault_rel, source_hash, page_no, enrich_profile, engine_sig)
                );
                CREATE INDEX IF NOT EXISTS idx_jobs_due ON jobs(status, next_retry_at, lease_until);
                """
            )
        return conn

    @classmethod
    def checkpoint_and_close(cls, mirrors_root: Path) -> None:
        db_p = Path(mirrors_root) / ENRICH_QUEUE_FILENAME
        if not db_p.is_file():
            return
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(db_p), timeout=5.0)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.commit()
        except sqlite3.Error:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    @classmethod
    def remove_queue_files(cls, mirrors_root: Path) -> None:
        mr = Path(mirrors_root)
        for suffix in ("", "-wal", "-shm"):
            target = mr / f"{ENRICH_QUEUE_FILENAME}{suffix}"
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass

    def set_active_meta(self, active_profile: str, active_engine_sig: str) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO vault_meta(key, value) VALUES('active_profile', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (active_profile,),
            )
            conn.execute(
                "INSERT INTO vault_meta(key, value) VALUES('active_engine_sig', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (active_engine_sig,),
            )
            conn.commit()
        finally:
            conn.close()

    def get_meta(self, key: str, default: str = "") -> str:
        if not self.db_path.is_file():
            return default
        conn = self._connect()
        try:
            row = conn.execute("SELECT value FROM vault_meta WHERE key=?", (key,)).fetchone()
            return str(row["value"]) if row is not None else default
        finally:
            conn.close()

    def enqueue_pages(
        self,
        vault_rel: str,
        source_hash: str,
        pages_1based: list[int],
        *,
        enrich_profile: str,
        engine_sig: str,
        redaction_epoch: int,
        engine: str = "",
        tier: str = "",
        max_attempts: int = MAX_ENRICH_ATTEMPTS,
    ) -> int:
        if not pages_1based:
            return 0
        now = time.time()
        inserted = 0
        conn = self._connect()
        try:
            for raw_pno in pages_1based:
                pno = max(1, int(raw_pno))
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO jobs (
                        vault_rel, source_hash, page_no, enrich_profile, engine_sig,
                        job_gen, redaction_epoch, engine, tier, status,
                        attempts, max_attempts, lease_owner, lease_token, lease_until,
                        next_retry_at, payload_md, last_error, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, 'pending', 0, ?, '', '', 0, 0, '', '', ?)
                    """,
                    (
                        vault_rel,
                        source_hash,
                        pno,
                        enrich_profile,
                        engine_sig,
                        int(redaction_epoch),
                        engine,
                        tier,
                        int(max_attempts),
                        now,
                    ),
                )
                inserted += int(cur.rowcount or 0)
            conn.commit()
            return inserted
        finally:
            conn.close()

    def has_active_or_done_job(
        self,
        vault_rel: str,
        source_hash: str,
        page_no: int,
        enrich_profile: str,
        engine_sig: str,
    ) -> bool:
        if not self.db_path.is_file():
            return False
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT status FROM jobs
                WHERE vault_rel=? AND source_hash=? AND page_no=? AND enrich_profile=? AND engine_sig=?
                """,
                (vault_rel, source_hash, int(page_no), enrich_profile, engine_sig),
            ).fetchone()
            return row is not None and str(row["status"]) in {"pending", "leased", "done"}
        finally:
            conn.close()

    def claim_batch(
        self,
        *,
        lease_owner: str,
        active_profile: str,
        active_engine_sig: str,
        batch_size: int = 6,
        lease_ttl_sec: float = DEFAULT_LEASE_TTL_SEC,
    ) -> list[dict[str, Any]]:
        """Reclaim expired leases and atomically lease up to `batch_size` due pages for one doc."""
        if not self.db_path.is_file():
            return []
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE jobs
                SET status = CASE WHEN attempts >= max_attempts THEN 'failed_permanent' ELSE 'pending' END,
                    lease_owner = '',
                    lease_token = '',
                    lease_until = 0,
                    updated_at = ?
                WHERE status = 'leased' AND lease_until > 0 AND lease_until <= ?
                """,
                (now, now),
            )
            seed = conn.execute(
                """
                SELECT vault_rel, source_hash, redaction_epoch, tier
                FROM jobs
                WHERE status = 'pending'
                  AND enrich_profile = ?
                  AND engine_sig = ?
                  AND next_retry_at <= ?
                ORDER BY updated_at ASC, page_no ASC
                LIMIT 1
                """,
                (active_profile, active_engine_sig, now),
            ).fetchone()
            if seed is None:
                conn.commit()
                return []
            rows = conn.execute(
                """
                SELECT * FROM jobs
                WHERE status = 'pending'
                  AND vault_rel = ?
                  AND source_hash = ?
                  AND enrich_profile = ?
                  AND engine_sig = ?
                  AND next_retry_at <= ?
                ORDER BY page_no ASC
                LIMIT ?
                """,
                (
                    str(seed["vault_rel"]),
                    str(seed["source_hash"]),
                    active_profile,
                    active_engine_sig,
                    now,
                    max(1, min(8, int(batch_size or 6))),
                ),
            ).fetchall()
            lease_token = secrets.token_hex(12)
            lease_until = now + max(10.0, float(lease_ttl_sec))
            claimed: list[dict[str, Any]] = []
            for r in rows:
                next_attempts = int(r["attempts"]) + 1
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'leased',
                        attempts = ?,
                        lease_owner = ?,
                        lease_token = ?,
                        lease_until = ?,
                        updated_at = ?
                    WHERE vault_rel=? AND source_hash=? AND page_no=?
                      AND enrich_profile=? AND engine_sig=? AND job_gen=?
                    """,
                    (
                        next_attempts,
                        lease_owner,
                        lease_token,
                        lease_until,
                        now,
                        str(r["vault_rel"]),
                        str(r["source_hash"]),
                        int(r["page_no"]),
                        str(r["enrich_profile"]),
                        str(r["engine_sig"]),
                        int(r["job_gen"]),
                    ),
                )
                d = dict(r)
                d["attempts"] = next_attempts
                d["lease_owner"] = lease_owner
                d["lease_token"] = lease_token
                d["lease_until"] = lease_until
                d["status"] = "leased"
                claimed.append(d)
            conn.commit()
            return claimed
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def verify_lease_still_valid(self, row: dict[str, Any]) -> bool:
        conn = self._connect()
        try:
            cur = conn.execute(
                """
                SELECT status, lease_token, job_gen FROM jobs
                WHERE vault_rel=? AND source_hash=? AND page_no=? AND enrich_profile=? AND engine_sig=?
                """,
                (
                    row["vault_rel"],
                    row["source_hash"],
                    int(row["page_no"]),
                    row["enrich_profile"],
                    row["engine_sig"],
                ),
            ).fetchone()
            return (
                cur is not None
                and str(cur["status"]) == "leased"
                and str(cur["lease_token"]) == str(row["lease_token"])
                and int(cur["job_gen"]) == int(row["job_gen"])
            )
        finally:
            conn.close()

    def mark_done_and_clear_payload(self, row: dict[str, Any], *, engine: str = "") -> bool:
        now = time.time()
        conn = self._connect()
        try:
            cur = conn.execute(
                """
                UPDATE jobs
                SET status = 'done',
                    engine = CASE WHEN ? != '' THEN ? ELSE engine END,
                    payload_md = '',
                    lease_owner = '',
                    lease_token = '',
                    lease_until = 0,
                    last_error = '',
                    updated_at = ?
                WHERE vault_rel=? AND source_hash=? AND page_no=?
                  AND enrich_profile=? AND engine_sig=?
                  AND lease_token=? AND job_gen=?
                """,
                (
                    engine,
                    engine,
                    now,
                    row["vault_rel"],
                    row["source_hash"],
                    int(row["page_no"]),
                    row["enrich_profile"],
                    row["engine_sig"],
                    row["lease_token"],
                    int(row["job_gen"]),
                ),
            )
            conn.commit()
            return int(cur.rowcount or 0) == 1
        finally:
            conn.close()

    def mark_retry(self, row: dict[str, Any], error_msg: str, *, retry_after_sec: float = 0.0) -> str:
        attempts = int(row.get("attempts") or 1)
        max_attempts = int(row.get("max_attempts") or MAX_ENRICH_ATTEMPTS)
        now = time.time()
        clean_err = apply_secret_scrub(str(error_msg))[:240]
        if attempts >= max_attempts:
            return self.mark_failed_permanent(row, clean_err)
        idx = min(len(BACKOFF_SCHEDULE_SEC) - 1, max(0, attempts - 1))
        delay = max(BACKOFF_SCHEDULE_SEC[idx], float(retry_after_sec or 0.0))
        conn = self._connect()
        try:
            conn.execute(
                """
                UPDATE jobs
                SET status = 'pending',
                    lease_owner = '',
                    lease_token = '',
                    lease_until = 0,
                    next_retry_at = ?,
                    payload_md = '',
                    last_error = ?,
                    updated_at = ?
                WHERE vault_rel=? AND source_hash=? AND page_no=?
                  AND enrich_profile=? AND engine_sig=?
                  AND lease_token=? AND job_gen=?
                """,
                (
                    now + delay,
                    clean_err,
                    now,
                    row["vault_rel"],
                    row["source_hash"],
                    int(row["page_no"]),
                    row["enrich_profile"],
                    row["engine_sig"],
                    row["lease_token"],
                    int(row["job_gen"]),
                ),
            )
            conn.commit()
            return "pending"
        finally:
            conn.close()

    def mark_failed_permanent(self, row: dict[str, Any], error_msg: str, *, status: str = "failed_permanent") -> str:
        now = time.time()
        clean_err = apply_secret_scrub(str(error_msg))[:240]
        conn = self._connect()
        try:
            conn.execute(
                """
                UPDATE jobs
                SET status = ?,
                    lease_owner = '',
                    lease_token = '',
                    lease_until = 0,
                    payload_md = '',
                    last_error = ?,
                    updated_at = ?
                WHERE vault_rel=? AND source_hash=? AND page_no=?
                  AND enrich_profile=? AND engine_sig=?
                  AND lease_token=? AND job_gen=?
                """,
                (
                    status,
                    clean_err,
                    now,
                    row["vault_rel"],
                    row["source_hash"],
                    int(row["page_no"]),
                    row["enrich_profile"],
                    row["engine_sig"],
                    row["lease_token"],
                    int(row["job_gen"]),
                ),
            )
            conn.commit()
            return status
        finally:
            conn.close()

    def mark_superseded(self, row: dict[str, Any], reason: str = "superseded") -> None:
        self.mark_failed_permanent(row, reason, status="superseded")

    def count_pending_for_doc(
        self,
        vault_rel: str,
        source_hash: str,
        enrich_profile: str,
        engine_sig: str,
    ) -> int:
        if not self.db_path.is_file():
            return 0
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM jobs
                WHERE vault_rel=? AND source_hash=? AND enrich_profile=? AND engine_sig=?
                  AND status IN ('pending', 'leased')
                """,
                (vault_rel, source_hash, enrich_profile, engine_sig),
            ).fetchone()
            return int(row["cnt"]) if row is not None else 0
        finally:
            conn.close()

    def record_dirty_doc(self, vault_rel: str) -> None:
        now = time.time()
        conn = self._connect()
        try:
            row_docs = conn.execute("SELECT value FROM vault_meta WHERE key='dirty_docs_json'").fetchone()
            docs: set[str] = set()
            if row_docs is not None:
                try:
                    parsed = json.loads(str(row_docs["value"]))
                    if isinstance(parsed, list):
                        docs = {str(x) for x in parsed if str(x)}
                except ValueError:
                    pass
            docs.add(vault_rel)
            conn.execute(
                "INSERT INTO vault_meta(key, value) VALUES('dirty_docs_json', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(sorted(docs), ensure_ascii=False),),
            )
            row_since = conn.execute("SELECT value FROM vault_meta WHERE key='dirty_since'").fetchone()
            if row_since is None or not str(row_since["value"] or "").strip():
                conn.execute(
                    "INSERT INTO vault_meta(key, value) VALUES('dirty_since', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(now),),
                )
            conn.commit()
        finally:
            conn.close()

    def get_dirty_state(self) -> tuple[list[str], float, float]:
        if not self.db_path.is_file():
            return [], 0.0, 0.0
        conn = self._connect()
        try:
            rows = {
                str(r["key"]): str(r["value"])
                for r in conn.execute(
                    "SELECT key, value FROM vault_meta WHERE key IN ('dirty_docs_json', 'dirty_since', 'last_full_rebuild_at')"
                ).fetchall()
            }
            docs: list[str] = []
            try:
                parsed = json.loads(rows.get("dirty_docs_json") or "[]")
                if isinstance(parsed, list):
                    docs = [str(x) for x in parsed if str(x)]
            except ValueError:
                docs = []
            try:
                dirty_since = float(rows.get("dirty_since") or 0.0)
            except ValueError:
                dirty_since = 0.0
            try:
                last_rebuild = float(rows.get("last_full_rebuild_at") or 0.0)
            except ValueError:
                last_rebuild = 0.0
            return docs, dirty_since, last_rebuild
        finally:
            conn.close()

    def clear_dirty_state(self) -> None:
        now = time.time()
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO vault_meta(key, value) VALUES('dirty_docs_json', '[]') "
                "ON CONFLICT(key) DO UPDATE SET value='[]'"
            )
            conn.execute(
                "INSERT INTO vault_meta(key, value) VALUES('dirty_since', '') "
                "ON CONFLICT(key) DO UPDATE SET value=''"
            )
            conn.execute(
                "INSERT INTO vault_meta(key, value) VALUES('last_full_rebuild_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(now),),
            )
            conn.commit()
        finally:
            conn.close()

    def prune_stale_rows(self, active_hashes_by_rel: dict[str, str]) -> int:
        if not self.db_path.is_file():
            return 0
        removed = 0
        conn = self._connect()
        try:
            rows = conn.execute("SELECT DISTINCT vault_rel, source_hash FROM jobs").fetchall()
            for r in rows:
                rel = str(r["vault_rel"])
                sh = str(r["source_hash"])
                if active_hashes_by_rel.get(rel) != sh:
                    cur = conn.execute(
                        "DELETE FROM jobs WHERE vault_rel=? AND source_hash=?",
                        (rel, sh),
                    )
                    removed += int(cur.rowcount or 0)
            conn.commit()
            return removed
        finally:
            conn.close()


def reconcile_vault_enrichment_queue(
    cfg: VaultConfig,
    providers: ResolvedEnrichmentProviders,
    queue: EnrichmentQueue,
    *,
    enqueue_targets: list[tuple[str, str, list[int]]] | None = None,
) -> int:
    """Manifest-only reconcile healing orphan `pending`, newly ready `unconfigured`, sig drift, and legacy 12p PDFs.

    Caller MUST hold ``cfg.index_root / '.enrich.lock'``.
    """
    if cfg.redaction_state not in REDACTION_ALLOW_ENRICH_STATES:
        return 0
    queue.set_active_meta(providers.profile, providers.engine_sig)
    if not providers.has_any_provider():
        return 0

    manifest = _read_json_dict(cfg.mirrors_root / ".manifest.json")
    enqueued_total = 0

    def _enqueue_for_rel(rel: str, src_hash: str, pages_1b: list[int]) -> None:
        nonlocal enqueued_total
        entry = manifest.get(rel)
        if not isinstance(entry, dict) or str(entry.get("hash") or "") != src_hash:
            return
        missing_pages = [
            int(p)
            for p in pages_1b
            if int(p) >= 1
            and not queue.has_active_or_done_job(rel, src_hash, int(p), providers.profile, providers.engine_sig)
        ]
        if missing_pages:
            enqueued_total += queue.enqueue_pages(
                rel,
                src_hash,
                missing_pages,
                enrich_profile=providers.profile,
                engine_sig=providers.engine_sig,
                redaction_epoch=int(cfg.redaction_epoch),
            )

    if enqueue_targets:
        for rel, src_hash, pages_1b in enqueue_targets:
            _enqueue_for_rel(rel, src_hash, pages_1b)

    for rel, entry in sorted(manifest.items()):
        if not isinstance(entry, dict):
            continue
        src_hash = str(entry.get("hash") or "").strip()
        if not src_hash:
            continue
        enrich_state = str(entry.get("enrich_state") or "").strip().lower()
        entry_prof = str(entry.get("enrich_profile") or "").strip().lower()
        entry_sig = str(entry.get("engine_sig") or "").strip()

        sidecar = _read_json_dict(cfg.mirrors_root / f"{rel}.json")
        vpages = [int(x) for x in (sidecar.get("visual_pages") or []) if isinstance(x, (int, float)) and int(x) >= 1]
        sc_meta = sidecar.get("metadata") if isinstance(sidecar.get("metadata"), dict) else {}
        is_legacy_12p = (
            rel.lower().endswith(".pdf")
            and int(sc_meta.get("pdf_scan_rev") or 0) < 2
            and int(sidecar.get("page_count") or 0) == 12
            and len(vpages) >= 12
        )
        if is_legacy_12p:
            # Probe full page count without mutating mirrors; pages 1..total re-enter queue cleanly.
            resolved = cfg.resolve_source_rel(rel)
            if resolved is not None and resolved[0].is_file():
                pdfinfo_bin = resolve_external_tool("pdfinfo")
                if pdfinfo_bin:
                    try:
                        p_out = subprocess.run(
                            [pdfinfo_bin, str(resolved[0])],
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=5.0,
                            check=False,
                        )
                        if p_out.returncode == 0:
                            m_tot = re.search(r"^Pages:\s*(\d+)\b", p_out.stdout, re.M)
                            if m_tot:
                                tot = min(cfg.max_pdf_scan_pages, int(m_tot.group(1)))
                                if tot > len(vpages):
                                    vpages = list(range(1, tot + 1))
                    except (OSError, subprocess.TimeoutExpired, ValueError):
                        pass

        need_heal = (
            enrich_state in {"pending", "unconfigured"}
            or is_legacy_12p
            or (bool(vpages) and (entry_prof != providers.profile or entry_sig != providers.engine_sig))
        )
        if not need_heal:
            continue
        if not vpages:
            vpages = [1] if rel.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff")) else []
        if vpages:
            _enqueue_for_rel(rel, src_hash, vpages)

    return enqueued_total


def _commit_phase_a_batch(
    cfg: VaultConfig,
    providers: ResolvedEnrichmentProviders,
    queue: EnrichmentQueue,
    rows: list[dict[str, Any]],
    results_by_pno: dict[int, OCRPageResult],
    provider_used: PageOCRProvider,
    *,
    vault_id: str,
    config_dir: Path | str | None,
) -> dict[str, Any]:
    """Commit staged page results under `index/.enrich.lock -> non-blocking mirrors/.sync.lock`."""
    from .sync import _splice_page_sentinel_into_markdown, _strip_legacy_generated_blocks

    stats = {"committed": 0, "superseded": 0, "failed": 0, "yielded": False}
    if not rows:
        return stats
    rel = str(rows[0]["vault_rel"])
    src_hash = str(rows[0]["source_hash"])
    batch_prof = str(rows[0]["enrich_profile"])
    batch_sig = str(rows[0]["engine_sig"])
    batch_epoch = int(rows[0]["redaction_epoch"])

    enrich_lock = cfg.index_root / ENRICH_LOCK_FILENAME
    sync_lock = cfg.mirrors_root / ".sync.lock"
    with file_lock(enrich_lock, blocking=True, timeout=10.0, busy_message="Enrich lock busy"):
        try:
            sync_ctx = file_lock(sync_lock, blocking=False, busy_message="Sync lock busy")
            sync_ctx.__enter__()
        except RuntimeError:
            # Yield cleanly so sync or redaction barrier is never starved.
            stats["yielded"] = True
            return stats
        try:
            try:
                live_cfg = VaultConfig.load(cfg.root, strict=True)
            except (OSError, ValueError):
                for r in rows:
                    queue.mark_superseded(r, "vault_config_unreadable")
                    stats["superseded"] += 1
                return stats

            manifest_path = live_cfg.mirrors_root / ".manifest.json"
            manifest = _read_json_dict(manifest_path)
            entry = manifest.get(rel)
            fence_reason = ""
            if live_cfg.redaction_state not in REDACTION_ALLOW_ENRICH_STATES:
                fence_reason = f"redaction_state:{live_cfg.redaction_state}"
            elif int(live_cfg.redaction_epoch) != batch_epoch:
                fence_reason = "redaction_epoch_changed"
            elif batch_prof != providers.profile or batch_sig != providers.engine_sig:
                fence_reason = "profile_or_sig_changed"
            elif not isinstance(entry, dict) or str(entry.get("hash") or "") != src_hash:
                fence_reason = "source_hash_changed"
            elif provider_used.is_remote_egress:
                target_url = str(getattr(provider_used, "base_url", "") or "")
                if not target_url and hasattr(provider_used, "vlm_provider"):
                    target_url = str(getattr(provider_used.vlm_provider, "base_url", "") or "")
                if target_url:
                    try:
                        assert_vault_llm_allowed(
                            live_cfg,
                            target_url,
                            vault_id=vault_id,
                            config_dir=config_dir,
                        )
                    except PermissionError:
                        fence_reason = "egress_revoked"
                elif resolve_vault_llm_egress(live_cfg.llm_egress, vault_sensitive=bool(live_cfg.sensitive)) == "forbid":
                    fence_reason = "egress_revoked"

            if fence_reason:
                for r in rows:
                    queue.mark_superseded(r, fence_reason)
                    stats["superseded"] += 1
                return stats

            mirror_file = live_cfg.mirrors_root / f"{rel}.md"
            sidecar_file = live_cfg.mirrors_root / f"{rel}.json"
            if not mirror_file.is_file():
                for r in rows:
                    queue.mark_superseded(r, "mirror_missing")
                    stats["superseded"] += 1
                return stats

            full_md = mirror_file.read_text(encoding="utf-8", errors="replace")
            frontmatter = ""
            body_md = full_md
            if full_md.startswith("---\n"):
                end_fm = full_md.find("\n---\n", 4)
                if end_fm != -1:
                    frontmatter = full_md[: end_fm + 5] + "\n"
                    body_md = full_md[end_fm + 5 :].lstrip("\n")

            sidecar = _read_json_dict(sidecar_file)
            sc_meta = sidecar.setdefault("metadata", {}) if isinstance(sidecar.get("metadata"), dict) else {}
            sidecar["metadata"] = sc_meta
            if not sc_meta.get("legacy_blocks_migrated"):
                body_md, cleaned = _strip_legacy_generated_blocks(body_md)
                if cleaned:
                    sc_meta["legacy_blocks_migrated"] = True

            pages_list = sidecar.get("pages") if isinstance(sidecar.get("pages"), list) else []
            page_by_num = {
                int(pg.get("page_num", -1)): pg
                for pg in pages_list
                if isinstance(pg, dict) and pg.get("page_num") is not None
            }
            enrich_map = sidecar.setdefault("enrichment", {})
            if not isinstance(enrich_map, dict):
                enrich_map = {}
                sidecar["enrichment"] = enrich_map
            visual_pages = [
                int(x) for x in (sidecar.get("visual_pages") or []) if isinstance(x, (int, float))
            ]
            anomaly_set = set(int(x) for x in (sc_meta.get("anomaly_visual_pages") or []))
            mirror_cap = effective_mirror_max_bytes(live_cfg, f"{rel}.md", manifest_entry=entry)
            is_pdf = rel.lower().endswith(".pdf")

            new_body = body_md
            size_halted = False
            any_written = False
            last_engine = provider_used.name
            committed_rows: list[dict[str, Any]] = []

            for r in sorted(rows, key=lambda x: int(x["page_no"])):
                pno = int(r["page_no"])
                if not queue.verify_lease_still_valid(r):
                    stats["superseded"] += 1
                    continue
                if size_halted:
                    queue.mark_failed_permanent(r, "size_limit", status="failed_size_limit")
                    stats["failed"] += 1
                    continue
                res = results_by_pno.get(pno)
                if res is None or not res.usable or not res.markdown.strip():
                    err_s = res.error_code if res else "empty"
                    queue.mark_failed_permanent(r, err_s or "empty")
                    stats["failed"] += 1
                    continue

                if is_pdf:
                    splice_mode = "replace" if (pno in anomaly_set or pno in visual_pages) else "append"
                    cand_body = _splice_page_sentinel_into_markdown(
                        new_body,
                        pno,
                        res.engine,
                        f"page-{pno:03d}.png",
                        res.markdown,
                        mode=splice_mode,
                    )
                else:
                    safe_cap = _sanitize_ocr_fragment(res.markdown, min_heading_level=2)
                    cand_body = f"# {Path(rel).stem}\n\n{safe_cap}\n"

                cand_total = (frontmatter + cand_body).encode("utf-8", errors="replace")
                if len(cand_total) > mirror_cap:
                    size_halted = True
                    queue.mark_failed_permanent(r, f"size_limit:{mirror_cap}", status="failed_size_limit")
                    stats["failed"] += 1
                    continue

                new_body = cand_body
                any_written = True
                last_engine = res.engine
                committed_rows.append(r)
                enrich_map[str(pno)] = {
                    "committed_profile": batch_prof,
                    "committed_engine_sig": batch_sig,
                    "committed_gen": int(r["job_gen"]),
                    "status": "done",
                    "engine": res.engine,
                    "mode": "replace" if (not is_pdf or pno in anomaly_set or pno in visual_pages) else "append",
                }
                if is_pdf:
                    pg_obj = page_by_num.get(pno - 1)
                    if pg_obj is not None:
                        pg_obj["blocks"] = [
                            {
                                "type": "Text",
                                "content": _sanitize_ocr_fragment(res.markdown, min_heading_level=3),
                                "format": "markdown",
                            }
                        ]
                if _effective_chars(res.markdown) >= 25:
                    visual_pages = [vp for vp in visual_pages if vp != pno]

            if any_written:
                sidecar["visual_pages"] = visual_pages
                if len(pages_list) > 100:
                    sc_text = json.dumps(sidecar, ensure_ascii=False, separators=(",", ":")) + "\n"
                else:
                    sc_text = json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n"
                if len(sc_text.encode("utf-8", errors="replace")) > MAX_SIDECAR_BYTES:
                    sidecar["pages"] = []
                    sidecar.setdefault("warnings", []).append("Sidecar pages omitted due to MAX_SIDECAR_BYTES")
                    sc_text = json.dumps(sidecar, ensure_ascii=False, separators=(",", ":")) + "\n"

                atomic_write_text(mirror_file, frontmatter + new_body)
                atomic_write_text(sidecar_file, sc_text)

                for r in committed_rows:
                    if queue.mark_done_and_clear_payload(r, engine=last_engine):
                        stats["committed"] += 1
                    else:
                        stats["superseded"] += 1

                rem_pending = queue.count_pending_for_doc(rel, src_hash, batch_prof, batch_sig)
                if is_pdf:
                    conv_name = _CONVERTER_BY_ENGINE.get(last_engine, "native-pdf+vlm")
                else:
                    conv_name = last_engine if last_engine in OCR_CONVERTERS else "vlm-caption"
                entry["converter"] = conv_name
                entry["enrich_profile"] = batch_prof
                entry["engine_sig"] = batch_sig
                entry["enrich_state"] = "pending" if (rem_pending > 0 or visual_pages) else "done"
                entry["enriched_at"] = iso_shanghai()
                manifest[rel] = entry
                atomic_write_text(
                    manifest_path,
                    json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                )
                queue.record_dirty_doc(rel)
        finally:
            sync_ctx.__exit__(None, None, None)
    return stats


def _maybe_run_phase_b_rebuild(
    cfg: VaultConfig,
    queue: EnrichmentQueue,
    *,
    force_rebuild: bool = False,
) -> dict[str, Any] | None:
    """Phase B debounced full index rebuild holding `index/.enrich.lock -> non-blocking mirrors/.sync.lock`."""
    dirty_docs, dirty_since, last_rebuild_at = queue.get_dirty_state()
    if not dirty_docs:
        return None
    manifest = _read_json_dict(cfg.mirrors_root / ".manifest.json")
    doc_count = max(1, len(manifest))
    threshold_docs = min(20, max(1, int(0.05 * doc_count)))
    now = time.time()
    age = (now - dirty_since) if dirty_since > 0 else 0.0
    since_last = (now - last_rebuild_at) if last_rebuild_at > 0 else float("inf")
    if not force_rebuild:
        if since_last < float(cfg.enrich_full_rebuild_min_interval_sec):
            return None
        if len(dirty_docs) < threshold_docs and age < DEFAULT_DEBOUNCE_SEC:
            return None

    enrich_lock = cfg.index_root / ENRICH_LOCK_FILENAME
    sync_lock = cfg.mirrors_root / ".sync.lock"
    with file_lock(enrich_lock, blocking=True, timeout=10.0, busy_message="Enrich lock busy"):
        try:
            sync_ctx = file_lock(sync_lock, blocking=False, busy_message="Sync lock busy")
            sync_ctx.__enter__()
        except RuntimeError:
            return None
        try:
            try:
                live_cfg = VaultConfig.load(cfg.root, strict=True)
            except (OSError, ValueError):
                return None
            if live_cfg.redaction_state not in REDACTION_ALLOW_ENRICH_STATES:
                return None
            from .indexer import rebuild_index

            idx_summary = rebuild_index(live_cfg.root)
            queue.clear_dirty_state()
            return idx_summary
        finally:
            sync_ctx.__exit__(None, None, None)


def process_vault_enrichment_once(
    vault_path: Path | str,
    *,
    vault_id: str = "",
    config_dir: Path | str | None = None,
    enrich_profile: str | None = None,
    vlm_provider: Any = None,
    ocr_provider: Any = None,
    ocr_cmd: str | None = None,
    ocr_http_url: str | None = None,
    local_cpu_provider: LocalCPUOCRProvider | None = None,
    drain: bool = False,
    max_batches: int = 0,
    force_rebuild: bool = False,
    cancel_event: threading.Event | None = None,
    lease_owner: str = "",
) -> dict[str, Any]:
    """Run reconcile, claim->OCR(no locks)->Phase A commit, and debounced Phase B rebuild."""
    vpath = Path(vault_path).expanduser().resolve()
    try:
        cfg = VaultConfig.load(vpath, strict=True)
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": f"vault_config_unreadable: {exc}", "committed": 0}

    if cfg.redaction_state not in REDACTION_ALLOW_ENRICH_STATES:
        return {
            "ok": True,
            "skipped": "redaction_blocked",
            "redaction_state": cfg.redaction_state,
            "committed": 0,
        }

    providers = resolve_vault_enrichment_providers(
        cfg,
        vault_id=vault_id,
        config_dir=config_dir,
        enrich_profile=enrich_profile,
        vlm_provider=vlm_provider,
        ocr_provider=ocr_provider,
        ocr_cmd=ocr_cmd,
        ocr_http_url=ocr_http_url,
        local_cpu_provider=local_cpu_provider,
    )
    queue = EnrichmentQueue(cfg.mirrors_root)
    owner = lease_owner or f"pid-{os.getpid()}-{threading.get_ident()}"

    enrich_lock = cfg.index_root / ENRICH_LOCK_FILENAME
    with file_lock(enrich_lock, blocking=True, timeout=10.0, busy_message="Enrich lock busy"):
        reconciled = reconcile_vault_enrichment_queue(cfg, providers, queue)

    summary: dict[str, Any] = {
        "ok": True,
        "profile": providers.profile,
        "engine_sig": providers.engine_sig,
        "reconciled": reconciled,
        "batches": 0,
        "committed": 0,
        "retried": 0,
        "failed": 0,
        "superseded": 0,
        "warnings": list(providers.warnings),
        "index": None,
    }

    if not providers.has_any_provider():
        return summary

    max_b = max(0, int(max_batches or 0))
    while True:
        if cancel_event is not None and cancel_event.is_set():
            break
        if max_b > 0 and summary["batches"] >= max_b:
            break

        with file_lock(enrich_lock, blocking=True, timeout=10.0, busy_message="Enrich lock busy"):
            # Re-verify strict vault state right before claiming
            try:
                cfg_chk = VaultConfig.load(vpath, strict=True)
            except (OSError, ValueError):
                break
            if cfg_chk.redaction_state not in REDACTION_ALLOW_ENRICH_STATES:
                summary["skipped"] = "redaction_blocked"
                break
            batch_rows = queue.claim_batch(
                lease_owner=owner,
                active_profile=providers.profile,
                active_engine_sig=providers.engine_sig,
                batch_size=6,
            )
        if not batch_rows:
            break

        summary["batches"] += 1
        rel = str(batch_rows[0]["vault_rel"])
        resolved = cfg.resolve_source_rel(rel)
        if resolved is None or not resolved[0].is_file():
            for r in batch_rows:
                queue.mark_superseded(r, "source_missing")
                summary["superseded"] += 1
            if not drain:
                break
            continue

        sidecar = _read_json_dict(cfg.mirrors_root / f"{rel}.json")
        sc_meta = sidecar.get("metadata") if isinstance(sidecar.get("metadata"), dict) else {}
        anomaly_set = set(int(x) for x in (sc_meta.get("anomaly_visual_pages") or []))
        is_anomaly = any(int(r["page_no"]) in anomaly_set for r in batch_rows)
        provider = providers.select_provider(is_anomaly=is_anomaly)
        if provider is None:
            for r in batch_rows:
                queue.mark_retry(r, "provider_unavailable")
                summary["retried"] += 1
            break

        pages_0based = [max(0, int(r["page_no"]) - 1) for r in batch_rows]
        # External OCR/VLM HTTP I/O runs with ZERO vault locks held.
        ocr_results = provider.extract_pages(resolved[0], pages_0based, cancel_event=cancel_event)
        res_by_pno: dict[int, OCRPageResult] = {}
        for item in ocr_results:
            res_by_pno[int(item.page_num) + 1] = item

        ready_rows: list[dict[str, Any]] = []
        for r in batch_rows:
            pno = int(r["page_no"])
            res = res_by_pno.get(pno)
            if res is None:
                queue.mark_retry(r, "missing_provider_page_result")
                summary["retried"] += 1
                continue
            if res.usable and res.markdown.strip():
                ready_rows.append(r)
                continue
            ecode = (res.error_code or "empty").strip()
            if ecode in RETRYABLE_ERROR_CODES:
                st_out = queue.mark_retry(r, ecode, retry_after_sec=res.retry_after_sec)
                if st_out == "pending":
                    summary["retried"] += 1
                else:
                    summary["failed"] += 1
            elif ecode in TERMINAL_ERROR_CODES:
                queue.mark_failed_permanent(r, ecode)
                summary["failed"] += 1
            else:
                queue.mark_failed_permanent(r, ecode)
                summary["failed"] += 1

        if ready_rows:
            c_stats = _commit_phase_a_batch(
                cfg,
                providers,
                queue,
                ready_rows,
                res_by_pno,
                provider,
                vault_id=vault_id,
                config_dir=config_dir,
            )
            summary["committed"] += c_stats["committed"]
            summary["superseded"] += c_stats["superseded"]
            summary["failed"] += c_stats["failed"]
            if c_stats["yielded"]:
                break

        if not drain:
            break

    idx_rep = _maybe_run_phase_b_rebuild(cfg, queue, force_rebuild=force_rebuild)
    if idx_rep is not None:
        summary["index"] = idx_rep
    return summary


class EnrichmentScheduler:
    """Single background daemon thread draining async enrichment queues across vaults."""

    def __init__(
        self,
        *,
        list_vaults_fn: Callable[[], list[tuple[str, Path]]],
        config_dir: Path | str,
        on_reindexed: Callable[[str, Path], None] | None = None,
        poll_interval_sec: float = 5.0,
    ) -> None:
        self._list_vaults_fn = list_vaults_fn
        self._config_dir = Path(config_dir).expanduser().resolve()
        self._on_reindexed = on_reindexed
        self._poll_interval = max(0.5, float(poll_interval_sec))
        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._wake_ev = threading.Event()
        self._thread: threading.Thread | None = None
        self._pending_vids: set[str] = set()
        self._paused_vids: set[str] = set()
        self._active_vid: str = ""
        self._active_cancel: threading.Event | None = None
        self._active_done = threading.Event()
        self._active_done.set()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_ev.clear()
            t = threading.Thread(target=self._run_loop, name="wctx-enrichment-scheduler", daemon=True)
            self._thread = t
            t.start()

    def stop(self, timeout_sec: float = 5.0) -> None:
        self._stop_ev.set()
        self._wake_ev.set()
        with self._lock:
            if self._active_cancel is not None:
                self._active_cancel.set()
            t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=timeout_sec)

    def notify_vault(self, vault_id: str) -> None:
        vid = str(vault_id or "").strip()
        if not vid:
            return
        with self._lock:
            self._pending_vids.add(vid)
        self._wake_ev.set()

    def pause_and_drain_vault(self, vault_id: str, *, timeout_sec: float = 15.0) -> bool:
        vid = str(vault_id or "").strip()
        deadline = time.monotonic() + max(0.2, float(timeout_sec))
        with self._lock:
            self._paused_vids.add(vid)
            self._pending_vids.discard(vid)
            is_active = self._active_vid == vid
            cancel_ev = self._active_cancel if is_active else None
            done_ev = self._active_done
        if cancel_ev is not None:
            cancel_ev.set()
        if is_active:
            rem = max(0.0, deadline - time.monotonic())
            return done_ev.wait(timeout=rem)
        return True

    def resume_vault(self, vault_id: str) -> None:
        vid = str(vault_id or "").strip()
        with self._lock:
            self._paused_vids.discard(vid)
        self._wake_ev.set()

    def run_vault_once(self, vault_id: str, vpath: Path, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            if vault_id in self._paused_vids:
                return {"ok": True, "skipped": "paused", "committed": 0}
            cancel_ev = threading.Event()
            self._active_vid = vault_id
            self._active_cancel = cancel_ev
            self._active_done.clear()
        try:
            rep = process_vault_enrichment_once(
                vpath,
                vault_id=vault_id,
                config_dir=self._config_dir,
                cancel_event=cancel_ev,
                **kwargs,
            )
            if rep.get("index") is not None and self._on_reindexed is not None:
                try:
                    self._on_reindexed(vault_id, vpath)
                except Exception:
                    pass
            return rep
        finally:
            with self._lock:
                self._active_vid = ""
                self._active_cancel = None
                self._active_done.set()

    def _run_loop(self) -> None:
        while not self._stop_ev.is_set():
            self._wake_ev.wait(timeout=self._poll_interval)
            self._wake_ev.clear()
            if self._stop_ev.is_set():
                return
            try:
                vaults = self._list_vaults_fn()
            except Exception:
                continue
            with self._lock:
                notified = set(self._pending_vids)
                self._pending_vids.clear()
                paused = set(self._paused_vids)
            ordered = sorted(vaults, key=lambda pair: (0 if pair[0] in notified else 1, pair[0]))
            for vid, vpath in ordered:
                if self._stop_ev.is_set():
                    return
                if vid in paused:
                    continue
                try:
                    if not (vpath / "mirrors" / ENRICH_QUEUE_FILENAME).is_file() and not (vpath / "史料_md" / ENRICH_QUEUE_FILENAME).is_file() and vid not in notified:
                        continue
                    self.run_vault_once(vid, vpath, drain=False)
                except Exception:
                    continue
