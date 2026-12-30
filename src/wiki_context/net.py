"""Host-independent TLS trust-store resolution for stdlib HTTPS clients.

Packaged desktop builds ship their own Python/OpenSSL (PyInstaller bundle). That
OpenSSL keeps a *compiled-in* CA file that belongs to a python.org framework
install::

    /Library/Frameworks/Python.framework/Versions/3.14/etc/openssl/cert.pem

When that framework version is not installed on the user's machine the bundle
starts with an empty trust store, so every outgoing HTTPS request fails with::

    <urlopen error [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed:
     unable to get local issuer certificate (_ssl.c:1085)>

The console then reports it verbatim as "「某库」文档整理失败：<urlopen error ...>",
which tells the user nothing actionable. This module resolves a trust store that
does not depend on the compiled-in path (env override -> bundled certifi ->
platform bundle -> OS store) and exposes it as a ready ``ssl.SSLContext``.
"""

from __future__ import annotations

import http.client
import ipaddress
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

#: Explicit user overrides, highest priority first. ``SSL_CERT_FILE`` is honoured
#: because it is the OpenSSL-native way to point at a bundle.
ENV_VARS: tuple[str, ...] = (
    "WCTX_CA_BUNDLE",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
)

#: Well-known CA bundles that exist without any Python package being installed.
PLATFORM_BUNDLES: dict[str, tuple[str, ...]] = {
    "darwin": (
        "/etc/ssl/cert.pem",
        "/usr/local/etc/openssl@3/cert.pem",
        "/usr/local/etc/openssl/cert.pem",
        "/opt/homebrew/etc/openssl@3/cert.pem",
        "/opt/homebrew/etc/openssl/cert.pem",
    ),
    "linux": (
        "/etc/ssl/certs/ca-certificates.crt",
        "/etc/pki/tls/certs/ca-bundle.crt",
        "/etc/ssl/ca-bundle.pem",
        "/etc/ssl/cert.pem",
    ),
    "win32": (),
}

_FIX_HINT = (
    "请任选一种方式修复后重试："
    "① 设置环境变量 WCTX_CA_BUNDLE=/etc/ssl/cert.pem（macOS/Linux 通用根证书包）；"
    "② 安装证书包 pip install certifi；"
    "③ 重新安装桌面版（新版本内置根证书，不再依赖宿主机 Python）。"
)


class TLSUnavailable(RuntimeError):
    """No usable CA bundle could be loaded, so HTTPS cannot be verified."""


@dataclass(frozen=True)
class TrustStore:
    """The CA bundle that outgoing HTTPS requests actually trust."""

    context: ssl.SSLContext
    source: str
    cafile: str
    ca_count: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": True,
            "source": self.source,
            "cafile": self.cafile,
            "ca_count": self.ca_count,
            "openssl": ssl.OPENSSL_VERSION,
        }


def _ca_count(ctx: ssl.SSLContext) -> int:
    try:
        return int(ctx.cert_store_stats().get("x509_ca") or 0)
    except (AttributeError, ssl.SSLError, ValueError):
        return 0


def _build_context(cafile: str | None) -> ssl.SSLContext | None:
    """Return a verifying context with at least one CA, else ``None``."""
    try:
        if cafile:
            ctx = ssl.create_default_context(cafile=cafile)
        else:
            ctx = ssl.create_default_context()
            ctx.load_default_certs()
    except (OSError, ValueError, ssl.SSLError):
        return None
    return ctx if _ca_count(ctx) > 0 else None


def _platform_key() -> str:
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform.startswith("win"):
        return "win32"
    return ""


def _certifi_bundle() -> str:
    """Bundled ``certifi`` CA file when the build shipped one."""
    try:
        import certifi  # optional dependency, present in packaged engines
    except Exception:  # pragma: no cover - depends on the interpreter
        return ""
    try:
        path = Path(certifi.where())
    except Exception:  # pragma: no cover - defensive
        return ""
    return str(path) if path.is_file() else ""


def candidate_bundles() -> list[tuple[str, str]]:
    """Ordered ``(source, cafile)`` candidates that exist on disk."""
    found: list[tuple[str, str]] = []
    for var in ENV_VARS:
        raw = (os.environ.get(var) or "").strip()
        if not raw:
            continue
        try:
            path = Path(raw).expanduser()
        except (OSError, ValueError):
            continue
        if path.is_file():
            found.append((f"env:{var}", str(path)))
    certifi_bundle = _certifi_bundle()
    if certifi_bundle:
        found.append(("certifi", certifi_bundle))
    for path_str in PLATFORM_BUNDLES.get(_platform_key(), ()):
        path = Path(path_str)
        if path.is_file():
            found.append(("platform", str(path)))
    return found


def _resolve() -> TrustStore:
    for source, cafile in candidate_bundles():
        ctx = _build_context(cafile)
        if ctx is not None:
            return TrustStore(context=ctx, source=source, cafile=cafile, ca_count=_ca_count(ctx))
    ctx = _build_context(None)  # Windows cert store / distro-installed OpenSSL defaults
    if ctx is not None:
        paths = ssl.get_default_verify_paths()
        return TrustStore(
            context=ctx,
            source="system",
            cafile=paths.cafile or paths.openssl_cafile or "",
            ca_count=_ca_count(ctx),
        )
    paths = ssl.get_default_verify_paths()
    missing = paths.openssl_cafile or paths.cafile or "未知路径"
    raise TLSUnavailable(
        "未找到可用的 TLS 根证书，HTTPS 请求无法完成。"
        f"当前 OpenSSL 默认证书位置为 {missing}（该文件不存在或为空）。"
        f"{_FIX_HINT}"
    )


@lru_cache(maxsize=1)
def trust_store() -> TrustStore:
    """Resolve (once per process) the CA bundle used for outgoing HTTPS."""
    return _resolve()


def ssl_context() -> ssl.SSLContext:
    """Ready-to-use verifying context for ``urllib.request.urlopen(..., context=...)``."""
    return trust_store().context


def describe_trust_store() -> dict[str, Any]:
    """Diagnostic view for ``wctx doctor`` / the console settings page."""
    try:
        return trust_store().as_dict()
    except TLSUnavailable as exc:
        return {"ok": False, "error": str(exc), "openssl": ssl.OPENSSL_VERSION}


def probe_tls(host: str, *, port: int = 443, timeout: float = 8.0, attempts: int = 2) -> dict[str, Any]:
    """Complete a real TLS handshake against ``host`` using the resolved trust store.

    Network hiccups are retried once; certificate failures are returned at once
    because they are deterministic (a retry cannot change the verdict).
    """
    result: dict[str, Any] = {"host": host, "port": port, "ok": False, "error": ""}
    try:
        ctx = ssl_context()
    except TLSUnavailable as exc:
        result["error"] = str(exc)
        return result
    started = time.perf_counter()
    for attempt in range(max(1, attempts)):
        try:
            with socket.create_connection((host, port), timeout=timeout) as sock:
                with ctx.wrap_socket(sock, server_hostname=host) as tls:
                    result["tls_version"] = tls.version() or ""
                    cert = tls.getpeercert() or {}
                    result["subject"] = str(cert.get("subject", ""))
                    result["issuer"] = str(cert.get("issuer", ""))
                    result["not_after"] = str(cert.get("notAfter", ""))
            result["ok"] = True
            result["error"] = ""
            break
        except ssl.SSLCertVerificationError as exc:
            result["error"] = format_network_error(exc, target=host)
            break
        except (OSError, ssl.SSLError, ValueError) as exc:
            result["error"] = f"无法与 {host}:{port} 建立 TLS 连接：{exc}"
            if attempt + 1 >= max(1, attempts):
                break
            time.sleep(0.6)
    result["latency_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
    return result


def _error_text(exc: BaseException) -> str:
    """Readable failure text without urllib's ``<urlopen error ...>`` wrapper."""
    text = str(exc).strip()
    if text.startswith("<urlopen error "):
        text = text[len("<urlopen error ") :]
        if text.endswith(">"):
            text = text[:-1]
    if not text:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, BaseException):
            text = str(reason)
    return text.strip()


def _looks_like_cert_failure(exc: BaseException, text: str) -> bool:
    if isinstance(exc, ssl.SSLCertVerificationError):
        return True
    return "CERTIFICATE_VERIFY_FAILED" in text or "certificate verify failed" in text


def format_network_error(exc: BaseException, *, target: str = "", timeout_sec: float | None = None) -> str:
    """Translate ``urllib``/``ssl``/socket failures into one actionable Chinese line."""
    where = f"（{target}）" if target else ""
    text = _error_text(exc)
    reason = getattr(exc, "reason", None)
    cert_probe = reason if isinstance(reason, BaseException) else exc

    if _looks_like_cert_failure(cert_probe, text):
        info = describe_trust_store()
        if info.get("ok"):
            return (
                f"TLS 证书校验失败{where}：系统已加载 {info.get('ca_count')} 个根证书"
                f"（来自 {info.get('cafile') or info.get('source')}），但目标站点证书不在其中。"
                "常见原因：公司代理/安全软件做了 HTTPS 中间人拦截、证书已过期，或域名配置有误。"
                "如属代理拦截，请把代理根证书加入 PEM 文件后用 WCTX_CA_BUNDLE 指向它。"
            )
        return (
            f"TLS 证书校验失败{where}：本机没有可用的根证书信任库，"
            f"因此无法验证任何 HTTPS 站点（原始报错：{text}）。{_FIX_HINT}"
        )

    if isinstance(exc, TimeoutError) or "timed out" in text.lower():
        suffix = f"（超过 {timeout_sec:g} 秒）" if timeout_sec else ""
        return f"连接{where}超时{suffix}，请检查网络或代理设置"

    if "Name or service not known" in text or "nodename nor servname" in text or "getaddrinfo" in text:
        return f"无法解析{where}的域名，请检查网络连通性或 DNS 设置"

    if "Connection refused" in text:
        return f"目标拒绝连接{where}，请确认服务地址与端口是否正确"

    return f"无法连接{where}：{text}"


#: Official API hostnames allowed to receive ambient vendor-specific environment keys.
#: Custom / third-party base URLs must use an explicit ``api_key`` or ``WCTX_API_KEY``
#: so ambient ``OPENAI_API_KEY`` / ``ANTHROPIC_API_KEY`` / ``DEEPSEEK_API_KEY`` secrets
#: are never sent to unintended hosts.
VENDOR_API_KEY_HOSTS: dict[str, frozenset[str]] = {
    "OPENAI_API_KEY": frozenset({"api.openai.com"}),
    "ANTHROPIC_API_KEY": frozenset({"api.anthropic.com"}),
    "DEEPSEEK_API_KEY": frozenset({"api.deepseek.com"}),
}

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

_PRIVATE_LAN_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("fc00::/7"),
)

_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")


def _parse_ip_unwrapped(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    h = (host or "").strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if not h or "%" in h:
        return None
    try:
        addr = ipaddress.ip_address(h)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _is_cgnat_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return isinstance(addr, ipaddress.IPv4Address) and (addr in _CGNAT_NETWORK)


def _is_disallowed_ssrf_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Reject link-local/metadata (169.254.0.0/16, fe80::/10), unspecified, and multicast IPs."""
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return bool(addr.is_link_local or addr.is_unspecified or addr.is_multicast)


def is_loopback_host(host: str) -> bool:
    """Return True for exact ``localhost`` or loopback IP literals (127/8, ::1, ::ffff:127/8)."""
    h = (host or "").strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if not h or "%" in h:
        return False
    if h == "localhost":
        return True
    addr = _parse_ip_unwrapped(h)
    return bool(addr is not None and addr.is_loopback)


def is_local_llm_url(url: str) -> bool:
    """Return True when ``url`` points to a local loopback LLM/VLM inference endpoint."""
    raw = (url or "").strip()
    if not raw:
        return False
    try:
        host = (urlparse(raw).hostname or "").strip().lower()
    except ValueError:
        return False
    return is_loopback_host(host)


def is_private_lan_host(host: str) -> bool:
    """Return True when ``host`` is an RFC1918 IPv4 or IPv6 ULA literal address."""
    addr = _parse_ip_unwrapped(host)
    if addr is None:
        return False
    if addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast:
        return False
    return any(addr in net for net in _PRIVATE_LAN_NETWORKS)


def _is_private_or_cgnat_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if _is_disallowed_ssrf_ip(addr):
        return False
    if addr.is_loopback:
        return True
    return _is_cgnat_ip(addr) or any(addr in net for net in _PRIVATE_LAN_NETWORKS)


def is_local_or_private_host(host: str) -> bool:
    """Return True when ``host`` is loopback or an RFC1918/ULA private LAN IP."""
    return is_loopback_host(host) or is_private_lan_host(host)


def is_private_or_local_llm_url(url: str) -> bool:
    """Return True when ``url`` points to a loopback or RFC1918/ULA private LAN endpoint."""
    raw = (url or "").strip()
    if not raw:
        return False
    try:
        host = (urlparse(raw).hostname or "").strip().lower()
    except ValueError:
        return False
    return is_local_or_private_host(host)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disallow HTTP 3xx redirects so outbound endpoints cannot bypass host/SSRF checks."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        try:
            fp.close()
        except Exception:
            pass
        raise RuntimeError(f"拒绝 HTTP {code} 重定向（Redirect blocked by SSRF policy）")


def validate_service_base_url(
    url: str,
    *,
    allow_hosts_env: str = "",
    allow_insecure_lan_http: bool = True,
    allow_insecure_http: bool = False,
) -> str:
    """Validate a non-LLM service URL (OCR HTTP server or remote gateway).

    Never reads ``WCTX_ALLOWED_LLM_HOSTS``. Allows plaintext ``http://`` for
    loopback, RFC1918/ULA/CGNAT IPs, explicit ``allow_insecure_http=True``, or
    non-IP intranet hostnames when ``allow_insecure_lan_http=True`` (post-DNS
    IP verification is enforced by ``resolve_and_pin_host()`` at connect time).
    """
    raw = (url or "").strip()
    if not raw:
        raise ValueError("Service endpoint URL must not be empty")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("Service endpoint URL must not contain control characters")
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    if scheme not in {"http", "https"} or not host:
        raise ValueError(f"Invalid service endpoint URL (expected http:// or https://): {raw}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Service endpoint URL must not embed username/password credentials")
    if "%" in host:
        raise ValueError("Service endpoint URL host must not contain IPv6 zone identifier")

    addr = _parse_ip_unwrapped(host)
    if addr is not None and _is_disallowed_ssrf_ip(addr):
        raise ValueError(f"Service endpoint IP '{host}' is disallowed by SSRF policy")

    if scheme == "http" and not allow_insecure_http:
        if addr is not None:
            if not _is_private_or_cgnat_ip(addr):
                raise ValueError(
                    f"Refusing plaintext HTTP service request to public IP '{host}'. Use https://."
                )
        elif not is_loopback_host(host) and not allow_insecure_lan_http:
            raise ValueError(
                f"Refusing plaintext HTTP service request to non-local host '{host}'. Use https://."
            )

    if allow_hosts_env:
        raw_allowlist = os.environ.get(allow_hosts_env, "").strip()
        if raw_allowlist and not is_loopback_host(host):
            allowed_hosts = {h.strip().lower() for h in raw_allowlist.split(",") if h.strip()}
            if host not in allowed_hosts:
                raise ValueError(
                    f"Service endpoint host '{host}' is not permitted by {allow_hosts_env}"
                )
    return raw.rstrip("/")


def resolve_and_pin_host(
    url: str,
    *,
    require_loopback: bool = False,
    require_private_or_loopback: bool = False,
) -> tuple[str, str, int]:
    """Resolve ``url`` hostname once and validate EVERY returned IP against SSRF rules.

    Returns ``(hostname, pinned_ip, port)`` suitable for TCP pinning while keeping
    the original hostname for HTTP ``Host`` headers and TLS SNI.
    """
    parsed = urlparse((url or "").strip())
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip()
    if scheme not in {"http", "https"} or not host:
        raise ValueError(f"Invalid URL for host pinning: {url}")
    if "%" in host:
        raise ValueError("Host must not contain IPv6 zone identifier")
    port = parsed.port or (443 if scheme == "https" else 80)

    literal_addr = _parse_ip_unwrapped(host)
    if literal_addr is not None:
        resolved_ips = [literal_addr]
        pinned_ip = str(literal_addr)
    else:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValueError(f"Failed to resolve host '{host}': {exc}") from exc
        resolved_ips = []
        seen_s: set[str] = set()
        for info in infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            ip_s = str(sockaddr[0])
            parsed_ip = _parse_ip_unwrapped(ip_s)
            if parsed_ip is None:
                continue
            norm_s = str(parsed_ip)
            if norm_s not in seen_s:
                seen_s.add(norm_s)
                resolved_ips.append(parsed_ip)
        if not resolved_ips:
            raise ValueError(f"Host '{host}' resolved to no usable IP addresses")
        pinned_ip = str(resolved_ips[0])

    for addr in resolved_ips:
        if _is_disallowed_ssrf_ip(addr):
            raise ValueError(f"Host '{host}' resolved to disallowed IP '{addr}' (SSRF policy)")
        if require_loopback and not addr.is_loopback:
            raise ValueError(f"Host '{host}' resolved to non-loopback IP '{addr}'")
        if require_private_or_loopback and not _is_private_or_cgnat_ip(addr):
            raise ValueError(f"Host '{host}' resolved to public IP '{addr}' (private/loopback required)")
    return host, pinned_ip, port


class PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTP connection pinned to a pre-validated IP while preserving original ``Host``."""

    def __init__(self, *args: Any, pinned_ip: str | None = None, **kwargs: Any) -> None:
        self._pinned_ip = pinned_ip
        super().__init__(*args, **kwargs)

    def connect(self) -> None:
        target_host = self._pinned_ip or self.host
        self.sock = self._create_connection((target_host, self.port), self.timeout, self.source_address)
        if self._tunnel_host:
            self._tunnel()


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection pinned to a pre-validated IP while preserving ``Host`` & TLS SNI."""

    def __init__(self, *args: Any, pinned_ip: str | None = None, **kwargs: Any) -> None:
        self._pinned_ip = pinned_ip
        super().__init__(*args, **kwargs)

    def connect(self) -> None:
        target_host = self._pinned_ip or self.host
        self.sock = self._create_connection((target_host, self.port), self.timeout, self.source_address)
        if self._tunnel_host:
            self._tunnel()
        server_hostname = self._tunnel_host if self._tunnel_host else self.host
        self.sock = self._context.wrap_socket(self.sock, server_hostname=server_hostname)


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, pinned_ip: str | None = None) -> None:
        super().__init__()
        self._pinned_ip = pinned_ip

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        def _factory(*args: Any, **kwargs: Any) -> PinnedHTTPConnection:
            return PinnedHTTPConnection(*args, pinned_ip=self._pinned_ip, **kwargs)

        return self.do_open(_factory, req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, *, context: Any, pinned_ip: str | None = None) -> None:
        super().__init__(context=context)
        self._pinned_ip = pinned_ip

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        def _factory(*args: Any, **kwargs: Any) -> PinnedHTTPSConnection:
            return PinnedHTTPSConnection(*args, pinned_ip=self._pinned_ip, **kwargs)

        return self.do_open(_factory, req, context=self._context)


def build_safe_opener(
    url: str,
    *,
    require_loopback: bool = False,
    require_private_or_loopback: bool = False,
    ssl_ctx: Any = None,
) -> tuple[urllib.request.OpenerDirector, str]:
    """Build a redirect-blocking, DNS-pinned stdlib ``OpenerDirector`` for ``url``."""
    _host, pinned_ip, _port = resolve_and_pin_host(
        url,
        require_loopback=require_loopback,
        require_private_or_loopback=require_private_or_loopback,
    )
    pinned_addr = _parse_ip_unwrapped(pinned_ip)
    disable_proxy = bool(pinned_addr is not None and _is_private_or_cgnat_ip(pinned_addr))
    proxy_handler = urllib.request.ProxyHandler({}) if disable_proxy else urllib.request.ProxyHandler()
    ctx = ssl_ctx if ssl_ctx is not None else ssl_context()
    opener = urllib.request.build_opener(
        proxy_handler,
        _NoRedirectHandler(),
        _PinnedHTTPHandler(pinned_ip=pinned_ip),
        _PinnedHTTPSHandler(context=ctx, pinned_ip=pinned_ip),
    )
    return opener, pinned_ip


def build_safe_llm_opener(
    url: str,
    *,
    require_loopback: bool = False,
    ssl_ctx: Any = None,
) -> tuple[urllib.request.OpenerDirector, str]:
    """Thin alias for outbound LLM/VLM calls using ``build_safe_opener``."""
    return build_safe_opener(
        url,
        require_loopback=require_loopback,
        require_private_or_loopback=False,
        ssl_ctx=ssl_ctx,
    )


def validate_llm_base_url(url: str, *, allow_insecure_http: bool = False) -> str:
    """Validate an outbound LLM/VLM endpoint URL before transmitting API credentials.

    Enforces:
    - ``https://`` scheme for public/non-private hosts, while loopback and RFC1918/ULA
      private LAN literal IPs may use ``http://`` (unless opted in via
      ``allow_insecure_http=True`` or ``WCTX_ALLOW_INSECURE_HTTP=1``);
    - No embedded userinfo credentials (``user:pass@host``);
    - Optional strict host allowlist via ``WCTX_ALLOWED_LLM_HOSTS`` (comma-separated).
    """
    raw = (url or "").strip()
    if not raw:
        raise ValueError("LLM endpoint URL must not be empty")
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    if scheme not in {"http", "https"} or not host:
        raise ValueError(f"Invalid LLM endpoint URL (expected https:// or local http://): {raw}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("LLM endpoint URL must not embed username/password credentials")
    if scheme == "http" and not is_local_or_private_host(host):
        env_allow = os.environ.get("WCTX_ALLOW_INSECURE_HTTP", "").strip() == "1"
        if not (allow_insecure_http or env_allow):
            raise ValueError(
                f"Refusing plaintext HTTP LLM request to non-local host '{host}'. "
                "Use https:// or set WCTX_ALLOW_INSECURE_HTTP=1 explicitly."
            )
    raw_allowlist = os.environ.get("WCTX_ALLOWED_LLM_HOSTS", "").strip()
    if raw_allowlist and not is_loopback_host(host):
        allowed_hosts = {h.strip().lower() for h in raw_allowlist.split(",") if h.strip()}
        if host not in allowed_hosts:
            raise ValueError(
                f"LLM endpoint host '{host}' is not permitted by WCTX_ALLOWED_LLM_HOSTS"
            )
    return raw.rstrip("/")


def resolve_llm_api_key(
    base_url: str,
    *,
    explicit_key: str | None = None,
    protocol: str = "openai",
    vlm: bool = False,
) -> str:
    """Resolve the API key for ``base_url`` without leaking vendor keys to foreign hosts.

    Resolution order:
    1. Explicit ``explicit_key`` argument;
    2. ``WCTX_VLM_API_KEY`` (when ``vlm=True``) or ``WCTX_API_KEY`` (explicitly bound to wiki-context);
    3. Ambient vendor keys (``ANTHROPIC_API_KEY``, ``OPENAI_API_KEY``, ``DEEPSEEK_API_KEY``),
       **only** when ``base_url`` targets that vendor's official hostname.
    """
    if explicit_key and explicit_key.strip():
        return explicit_key.strip()
    if vlm:
        vlm_key = os.environ.get("WCTX_VLM_API_KEY", "").strip()
        if vlm_key:
            return vlm_key
    wctx_key = os.environ.get("WCTX_API_KEY", "").strip()
    if wctx_key:
        return wctx_key

    try:
        host = (urlparse((base_url or "").strip()).hostname or "").strip().lower()
    except ValueError:
        host = ""
    if not host:
        return ""

    proto = (protocol or "openai").strip().lower()
    if proto == "anthropic":
        candidates: tuple[str, ...] = ("ANTHROPIC_API_KEY",)
    elif vlm:
        candidates = ("OPENAI_API_KEY",)
    else:
        candidates = ("OPENAI_API_KEY", "DEEPSEEK_API_KEY")

    for env_name in candidates:
        if host in VENDOR_API_KEY_HOSTS.get(env_name, frozenset()):
            val = os.environ.get(env_name, "").strip()
            if val:
                return val
    return ""
