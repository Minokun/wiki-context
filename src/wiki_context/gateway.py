"""Multi-Vault Streamable HTTP MCP + REST Context Gateway (`wctx gateway`).

Supports hosting one or multiple vaults in a single threaded process:
- `POST /mcp` (default vault) & `POST /mcp/<vault_id>` (named vault) — Streamable HTTP MCP
  (`202 Accepted` on JSON-RPC notifications, `405` on GET SSE probe, `200` on DELETE)
- `POST /v1/context`, `POST /v1/read` & `POST /v1/search` — Lightweight REST APIs
- `GET /v1/vaults` & `GET /v1/whoami` — Authenticated discovery
- `GET /healthz` — Unauthenticated liveness & generation probe
- Constant-time SHA-256 Bearer Token authentication + hot-reloaded JSON token/ACL file.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import urlparse

from .context import PrefixACLPolicy, Principal
from .mcp_server import KBService, handle_jsonrpc_message
from .time_utils import iso_shanghai, parse_iso_shanghai

if TYPE_CHECKING:
    from .telemetry import TelemetryStore

MAX_HTTP_BODY_BYTES = 1 * 1024 * 1024
VALID_LLM_EGRESS_POLICIES = frozenset({"allow", "only_local", "forbid"})


def normalize_llm_egress_policy(raw: Any) -> str:
    """Normalize optional provider LLM egress policy; returns '' when undeclared."""
    s = str(raw or "").strip().lower()
    return s if s in VALID_LLM_EGRESS_POLICIES else ""


def resolve_effective_llm_egress(token_policy: str, *, vault_sensitive: bool) -> str:
    """Resolve authoritative effective egress value on the gateway.

    Iron law: a ``sensitive=True`` vault paired with an undeclared/legacy/env/allow
    token MUST NEVER return ``undeclared`` or ``allow``; it resolves to at least
    ``only_local`` (or ``forbid`` if the token explicitly forbids egress).
    """
    norm = normalize_llm_egress_policy(token_policy)
    if norm == "forbid":
        return "forbid"
    if vault_sensitive:
        return "only_local"
    if norm in {"allow", "only_local"}:
        return norm
    return "undeclared"


def _sha256_hex(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def normalize_expires_at(raw: str | None) -> str:
    """Validate and normalize an optional ISO-8601 expiration timestamp to Asia/Shanghai (+08:00)."""
    s = str(raw or "").strip()
    if not s:
        return ""
    parsed = parse_iso_shanghai(s)
    if parsed is None:
        raise ValueError(f"过期时间格式无效（需 ISO-8601 时间）: {raw}")
    return iso_shanghai(parsed)


def parse_expires_epoch(expires_at: str | None) -> float | None:
    """Parse an ISO-8601 expiration timestamp into a Unix epoch float, or None if unset/invalid."""
    s = str(expires_at or "").strip()
    if not s:
        return None
    parsed = parse_iso_shanghai(s)
    return parsed.timestamp() if parsed is not None else None


def is_token_expired(expires_at: str | None, now_ts: float | None = None) -> bool:
    """Return True if `expires_at` is configured and strictly at or before `now_ts`."""
    exp_epoch = parse_expires_epoch(expires_at)
    if exp_epoch is None:
        return False
    cur = time.time() if now_ts is None else float(now_ts)
    return cur >= exp_epoch


def normalize_client_ip(raw: str | None) -> str:
    """Normalize a client IP string, unwrapping IPv4-mapped IPv6 addresses."""
    s = str(raw or "").strip()
    if not s:
        return ""
    if s.startswith("[") and "]" in s:
        s = s[1:s.index("]")]
    # Strip zone index on IPv6 link-local addresses (e.g. fe80::1%en0)
    if "%" in s:
        s = s.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(s)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return str(addr)
    except ValueError:
        return s[:64]


def is_loopback_ip(raw: str | None) -> bool:
    """Return True if `raw` parses as a loopback IP address or loopback-only network."""
    norm = normalize_client_ip(raw)
    if not norm:
        return False
    try:
        if "/" in norm:
            net = ipaddress.ip_network(norm, strict=False)
            return bool(net.is_loopback)
        return bool(ipaddress.ip_address(norm).is_loopback)
    except ValueError:
        return False


def normalize_ip_rule(raw: str | None) -> str:
    """Validate and canonicalize a single IP address or CIDR rule."""
    s = str(raw or "").strip()
    if not s:
        raise ValueError("IP 或网段不能为空")
    if "/" in s:
        try:
            net = ipaddress.ip_network(s, strict=False)
        except ValueError as exc:
            raise ValueError(f"无效的网段规则: {s}") from exc
        return str(net)
    try:
        addr = ipaddress.ip_address(s)
    except ValueError as exc:
        raise ValueError(f"无效的 IP 地址: {s}") from exc
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return str(addr)


def _dedupe_rules(rules: Any, *, strict: bool, reject_loopback: bool = False) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    if not isinstance(rules, list):
        return out
    for item in rules:
        raw = str(item or "").strip()
        if not raw:
            continue
        try:
            norm = normalize_ip_rule(raw)
        except ValueError:
            if strict:
                raise
            continue
        if is_loopback_ip(norm):
            if reject_loopback:
                raise ValueError("不能禁止本机回环地址 (127.0.0.1 / ::1)")
            continue
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def normalize_ip_policy(raw: dict[str, Any] | None, *, strict: bool = False) -> dict[str, Any]:
    """Normalize a global IP access policy dict (`mode`, `allowed_ips`, `blocked_ips`)."""
    src = raw if isinstance(raw, dict) else {}
    raw_mode = str(src.get("mode") or "blocklist").strip().lower()
    if strict and raw_mode not in {"blocklist", "allowlist"}:
        raise ValueError(f"不支持的 IP 策略模式: {raw_mode}")
    mode = "allowlist" if raw_mode == "allowlist" else "blocklist"
    allowed_ips = _dedupe_rules(src.get("allowed_ips"), strict=strict, reject_loopback=False)
    blocked_ips = _dedupe_rules(src.get("blocked_ips"), strict=strict, reject_loopback=strict)
    return {
        "mode": mode,
        "allowed_ips": allowed_ips,
        "blocked_ips": blocked_ips,
    }


def _parse_rule_networks(rules: list[str] | tuple[str, ...]) -> tuple[ipaddress._BaseNetwork, ...]:
    nets: list[ipaddress._BaseNetwork] = []
    for r in rules:
        s = str(r or "").strip()
        if not s:
            continue
        try:
            if "/" in s:
                nets.append(ipaddress.ip_network(s, strict=False))
            else:
                addr = ipaddress.ip_address(s)
                if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                    addr = addr.ipv4_mapped
                nets.append(ipaddress.ip_network(addr))
        except ValueError:
            continue
    return tuple(nets)


def ip_matches_rules(ip_str: str, rules: list[str] | tuple[str, ...]) -> bool:
    """Return True if `ip_str` falls within any IP or CIDR in `rules`."""
    norm = normalize_client_ip(ip_str)
    if not norm:
        return False
    try:
        addr = ipaddress.ip_address(norm)
    except ValueError:
        return False
    for net in _parse_rule_networks(rules):
        if addr.version == net.version and addr in net:
            return True
    return False


class TokenRegistry:
    """Bearer token store supporting env (`WCTX_TOKENS` / `GW_KB_TOKENS`) and mtime-reloaded JSON file."""

    def __init__(self, *, env_tokens: str = "", token_file: Path | str | None = None):
        self._env_entries: list[tuple[str, Principal, float | None, bool]] = []
        self._file_path = Path(token_file).expanduser().resolve() if token_file else None
        self._file_mtime_ns: int | None = None
        self._file_entries: list[tuple[str, Principal, float | None, bool]] = []
        self._token_meta: dict[str, dict[str, str]] = {}
        self._file_acl: dict[str, dict[str, list[str]]] = {}
        self._file_ip_policy: dict[str, Any] = normalize_ip_policy(None)
        self._allowed_ip_nets: tuple[ipaddress._BaseNetwork, ...] = ()
        self._blocked_ip_nets: tuple[ipaddress._BaseNetwork, ...] = ()
        self._lock = threading.Lock()

        raw_env = (
            env_tokens
            or os.environ.get("WCTX_TOKENS")
            or os.environ.get("GW_KB_TOKENS")
            or ""
        ).strip()
        for item in raw_env.split(","):
            item = item.strip()
            if not item or ":" not in item:
                continue
            uid_part, secret = item.split(":", 1)
            uid_clean = uid_part.strip()
            sec_clean = secret.strip()
            if uid_clean and sec_clean:
                self._env_entries.append((_sha256_hex(sec_clean), Principal(uid=uid_clean, groups=("all",)), None, False))

        self._reload_file_if_needed()

    def _reload_file_if_needed(self) -> None:
        if self._file_path is None or not self._file_path.is_file():
            return
        try:
            st = self._file_path.stat()
        except OSError:
            return
        with self._lock:
            if st.st_mtime_ns == self._file_mtime_ns:
                return
            try:
                data = json.loads(self._file_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return

            entries: list[tuple[str, Principal, float | None, bool]] = []
            token_meta: dict[str, dict[str, str]] = {}
            tokens_list = data.get("tokens") if isinstance(data, dict) else data
            if isinstance(tokens_list, list):
                for row in tokens_list:
                    if not isinstance(row, dict):
                        continue
                    uid = str(row.get("uid") or "").strip()
                    if not uid:
                        continue
                    disabled = bool(row.get("disabled") is True)
                    groups = tuple(str(g) for g in (row.get("groups") or ["all"]))
                    raw_av = row.get("allowed_vaults")
                    if isinstance(raw_av, list) and raw_av:
                        allowed_vaults = tuple(str(v).strip() for v in raw_av if str(v).strip()) or ("*",)
                    else:
                        allowed_vaults = ("*",)
                    tok_sha = str(row.get("token_sha256") or "").strip().lower()
                    if not tok_sha and row.get("token"):
                        tok_sha = _sha256_hex(str(row["token"]))
                    exp_epoch = parse_expires_epoch(row.get("expires_at"))
                    egress_pol = normalize_llm_egress_policy(row.get("llm_egress_policy"))
                    if len(tok_sha) == 64:
                        entries.append((
                            tok_sha,
                            Principal(uid=uid, groups=groups, allowed_vaults=allowed_vaults),
                            exp_epoch,
                            disabled,
                        ))
                        token_meta.setdefault(tok_sha, {"llm_egress_policy": egress_pol})

            acl_cfg = data.get("acl") if isinstance(data, dict) and isinstance(data.get("acl"), dict) else {}
            ip_pol = normalize_ip_policy(data.get("ip_policy") if isinstance(data, dict) else None)
            self._file_entries = entries
            self._token_meta = token_meta
            self._file_acl = acl_cfg
            self._file_ip_policy = ip_pol
            self._allowed_ip_nets = _parse_rule_networks(ip_pol["allowed_ips"])
            self._blocked_ip_nets = _parse_rule_networks(ip_pol["blocked_ips"])
            self._file_mtime_ns = st.st_mtime_ns

    def force_reload(self) -> None:
        with self._lock:
            self._file_mtime_ns = None
        self._reload_file_if_needed()

    @property
    def acl_rules(self) -> dict[str, dict[str, list[str]]]:
        self._reload_file_if_needed()
        return self._file_acl

    @property
    def ip_policy(self) -> dict[str, Any]:
        self._reload_file_if_needed()
        return {
            "mode": self._file_ip_policy["mode"],
            "allowed_ips": list(self._file_ip_policy["allowed_ips"]),
            "blocked_ips": list(self._file_ip_policy["blocked_ips"]),
        }

    def check_ip_access(self, ip_str: str) -> tuple[bool, str]:
        """Check global IP access rules (`(allowed, reason)`). Loopback is always permitted."""
        norm = normalize_client_ip(ip_str)
        if not norm or is_loopback_ip(norm):
            return True, "loopback"
        self._reload_file_if_needed()
        try:
            addr = ipaddress.ip_address(norm)
        except ValueError:
            # Unparseable address cannot match explicit CIDR rules; allow in blocklist, hold in allowlist.
            if self._file_ip_policy["mode"] == "allowlist":
                return False, "pending"
            return True, "allowed"

        with self._lock:
            mode = self._file_ip_policy["mode"]
            blocked_nets = self._blocked_ip_nets
            allowed_nets = self._allowed_ip_nets

        for net in blocked_nets:
            if addr.version == net.version and addr in net:
                return False, "blocked"
        if mode == "allowlist":
            for net in allowed_nets:
                if addr.version == net.version and addr in net:
                    return True, "allowed"
            return False, "pending"
        return True, "allowed"

    @property
    def has_any_token(self) -> bool:
        self._reload_file_if_needed()
        return bool(self._env_entries or any(not disabled for _, _, _, disabled in self._file_entries))

    def authenticate_with_reason(self, auth_header: str) -> tuple[Principal | None, str]:
        if not auth_header or not auth_header.lower().startswith("bearer "):
            return None, "missing"
        raw_token = auth_header[7:].strip()
        if not raw_token:
            return None, "missing"
        self._reload_file_if_needed()
        cand_hash = _sha256_hex(raw_token)
        now_ts = time.time()
        matched_principal: Principal | None = None
        matched_exp: float | None = None
        matched_disabled = False
        found = False
        for digest, principal, exp_epoch, disabled in (*self._env_entries, *self._file_entries):
            if hmac.compare_digest(cand_hash, digest):
                found = True
                matched_principal = principal
                matched_exp = exp_epoch
                matched_disabled = disabled
                break
        if not found or matched_principal is None:
            return None, "invalid"
        if matched_disabled:
            return None, "disabled"
        if matched_exp is not None and now_ts >= matched_exp:
            return None, "expired"
        return matched_principal, "ok"

    def get_token_llm_egress_policy(self, auth_header: str) -> str:
        """Return declared ``llm_egress_policy`` for the Bearer token, or '' if undeclared/env."""
        if not auth_header or not auth_header.lower().startswith("bearer "):
            return ""
        raw_token = auth_header[7:].strip()
        if not raw_token:
            return ""
        self._reload_file_if_needed()
        cand_hash = _sha256_hex(raw_token)
        with self._lock:
            for digest, _, _, _ in self._env_entries:
                if hmac.compare_digest(cand_hash, digest):
                    return ""
            meta = self._token_meta.get(cand_hash)
            return str(meta.get("llm_egress_policy") or "") if isinstance(meta, dict) else ""

    def authenticate(self, auth_header: str) -> Principal | None:
        return self.authenticate_with_reason(auth_header)[0]


class MultiVaultGateway:
    """Manages one or more `KBService` instances behind a single HTTP server."""

    def __init__(
        self,
        vault_map: dict[str, Path | str],
        *,
        tokens: TokenRegistry,
        allow_empty_vaults: bool = False,
        telemetry: TelemetryStore | None = None,
        instance_id: str = "",
        fp: str = "",
        on_redeem_pairing: Callable[[str, str, str], dict[str, Any]] | None = None,
    ):
        if not vault_map and not allow_empty_vaults:
            raise ValueError("At least one vault must be configured for MultiVaultGateway")
        self.tokens = tokens
        self.telemetry = telemetry
        self.instance_id = instance_id
        self.fp = fp
        self.on_redeem_pairing = on_redeem_pairing
        self._lock = threading.RLock()
        self.services: dict[str, KBService] = {}
        self.default_vault_id: str = ""
        for vid, vpath in vault_map.items():
            self.upsert_vault(vid, vpath)

    def _build_policy(self, vpath: Path | str) -> PrefixACLPolicy:
        from .config import VaultConfig

        vcfg = VaultConfig.load(vpath)

        def _rules() -> dict[str, dict[str, list[str]]]:
            merged = dict(vcfg.acl_rules)
            merged.update(self.tokens.acl_rules)
            return merged

        return PrefixACLPolicy(_rules, allow_when_unconfigured=True)

    def upsert_vault(self, vault_id: str, vault_path: Path | str) -> KBService:
        clean_id = vault_id.strip().strip("/")
        if not clean_id:
            raise ValueError("vault_id cannot be empty")
        svc = KBService(
            vault_path,
            policy=self._build_policy(vault_path),
            telemetry=self.telemetry,
            telemetry_vault_id=clean_id,
            telemetry_mode="http",
        )
        with self._lock:
            old = self.services.get(clean_id)
            self.services[clean_id] = svc
            if not self.default_vault_id or self.default_vault_id not in self.services:
                self.default_vault_id = clean_id
        if old is not None:
            old.close()
        return svc

    def remove_vault(self, vault_id: str) -> bool:
        clean_id = vault_id.strip().strip("/")
        with self._lock:
            old = self.services.pop(clean_id, None)
            if self.default_vault_id == clean_id:
                self.default_vault_id = next(iter(self.services), "")
        if old is not None:
            old.close()
            return True
        return False

    def close(self) -> None:
        with self._lock:
            svcs = list(self.services.values())
            self.services.clear()
        for svc in svcs:
            svc.close()

    def resolve_vault_and_service(self, vault_id: str | None) -> tuple[str, KBService | None]:
        with self._lock:
            vid = vault_id if vault_id else self.default_vault_id
            if not vid:
                return "", None
            return vid, self.services.get(vid)

    def resolve_service(self, vault_id: str | None) -> KBService | None:
        return self.resolve_vault_and_service(vault_id)[1]


class _HighBacklogHTTPServer(ThreadingHTTPServer):
    request_queue_size = 128
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, RequestHandlerClass, *, max_workers: int = 32):
        self._worker_sem = threading.BoundedSemaphore(max_workers)
        super().__init__(server_address, RequestHandlerClass)

    def process_request_thread(self, request, client_address) -> None:
        with self._worker_sem:
            super().process_request_thread(request, client_address)


class GatewayRoutesMixin:
    """Reusable HTTP route handlers for `/healthz`, `/mcp*`, and `/v1/*`."""

    gateway: MultiVaultGateway

    def _send_json(self, status: int, payload: dict | list, extra_headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)  # type: ignore[attr-defined]
            self.send_header("Content-Type", "application/json; charset=utf-8")  # type: ignore[attr-defined]
            self.send_header("Content-Length", str(len(raw)))  # type: ignore[attr-defined]
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)  # type: ignore[attr-defined]
            self.end_headers()  # type: ignore[attr-defined]
            self.wfile.write(raw)  # type: ignore[attr-defined]
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _send_empty(self, status: int, extra_headers: dict[str, str] | None = None) -> None:
        try:
            self.send_response(status)  # type: ignore[attr-defined]
            self.send_header("Content-Length", "0")  # type: ignore[attr-defined]
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)  # type: ignore[attr-defined]
            self.end_headers()  # type: ignore[attr-defined]
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _client_ip(self) -> str:
        addr = getattr(self, "client_address", None)
        peer_raw = addr[0] if (isinstance(addr, (tuple, list)) and len(addr) >= 1) else ""
        peer = normalize_client_ip(str(peer_raw or ""))
        # Only trust proxy forwarding headers when the direct TCP peer is loopback (e.g. local Nginx/Caddy).
        if is_loopback_ip(peer):
            headers = getattr(self, "headers", None)
            if headers is not None:
                x_real = str(headers.get("X-Real-IP") or "").strip()
                if x_real:
                    cand = normalize_client_ip(x_real)
                    if cand:
                        return cand
                xff = str(headers.get("X-Forwarded-For") or "").strip()
                if xff:
                    first = xff.split(",", 1)[0].strip()
                    cand = normalize_client_ip(first)
                    if cand:
                        return cand
        return peer

    def _record_ip_activity(
        self,
        *,
        client_ip: str,
        status: str,
        uid: str = "",
        vault_id: str = "",
        path: str = "",
    ) -> None:
        telemetry = getattr(self.gateway, "telemetry", None)
        if telemetry is None or not client_ip:
            return
        headers = getattr(self, "headers", None)
        ua = str(headers.get("User-Agent") or "")[:96] if headers is not None else ""
        telemetry.record_ip_activity(
            ip=client_ip,
            status=status,
            uid=uid,
            vault_id=vault_id,
            client=ua,
            path=path,
        )

    def _require_auth(self, *, vault_id: str = "", path: str = "") -> Principal | None:
        client_ip = self._client_ip()
        p, reason = self.gateway.tokens.authenticate_with_reason(self.headers.get("Authorization") or "")  # type: ignore[attr-defined]
        ip_ok, ip_reason = self.gateway.tokens.check_ip_access(client_ip)
        if not ip_ok:
            self._record_ip_activity(
                client_ip=client_ip,
                status="pending" if ip_reason == "pending" else "blocked",
                uid=p.uid if p is not None else "",
                vault_id=vault_id,
                path=path,
            )
            self._send_json(
                403,
                {"error": f"Forbidden: client IP '{client_ip}' is not allowed ({ip_reason})"},
            )
            return None
        if p is None:
            self._record_ip_activity(
                client_ip=client_ip,
                status="expired" if reason == "expired" else "unauthorized",
                uid="",
                vault_id=vault_id,
                path=path,
            )
            msg = (
                "Unauthorized: Bearer token expired"
                if reason == "expired"
                else "Unauthorized: valid Bearer token required"
            )
            self._send_json(
                401,
                {"error": msg},
                {"WWW-Authenticate": 'Bearer realm="wiki-context"'},
            )
            return None
        self._record_ip_activity(
            client_ip=client_ip,
            status="allowed",
            uid=p.uid,
            vault_id=vault_id,
            path=path,
        )
        return p

    def _read_json_body(self, max_bytes: int = MAX_HTTP_BODY_BYTES) -> tuple[dict | list | None, str | None]:
        try:
            length = int(self.headers.get("Content-Length") or "0")  # type: ignore[attr-defined]
        except ValueError:
            return None, "Invalid Content-Length"
        if length <= 0:
            return {}, None
        if length > max_bytes:
            return None, f"Payload exceeds {max_bytes} bytes"
        raw = self.rfile.read(length)  # type: ignore[attr-defined]
        try:
            return json.loads(raw.decode("utf-8")), None
        except ValueError:
            return None, "Invalid JSON payload"

    def _match_mcp_route(self, path: str) -> tuple[bool, str, KBService | None]:
        if path == "/mcp":
            vid, svc = self.gateway.resolve_vault_and_service(None)
            return True, vid, svc
        if path.startswith("/mcp/"):
            req_vid = path[len("/mcp/"):].strip("/")
            vid, svc = self.gateway.resolve_vault_and_service(req_vid)
            return True, vid, svc
        return False, "", None

    def try_gateway_get(self, path: str) -> bool:
        if path == "/healthz":
            auth_hdr = self.headers.get("Authorization") or ""
            user = self.gateway.tokens.authenticate(auth_hdr) if auth_hdr else None
            vaults_stat = {}
            def_vid = ""
            if user is not None:
                with self.gateway._lock:
                    items = list(self.gateway.services.items())
                    raw_def = self.gateway.default_vault_id
                for vid, svc in items:
                    if user.can_access_vault(vid):
                        st = svc.tool_status()
                        vaults_stat[vid] = {
                            "name": svc.cfg.name,
                            "generation_id": st["generation_id"],
                            "docs": st["docs"],
                            "source_bytes": int(st.get("source_bytes") or 0),
                            "workspace_bytes": int(st.get("workspace_bytes") or 0),
                            "sections": st["sections"],
                        }
                def_vid = (
                    raw_def
                    if (raw_def and user.can_access_vault(raw_def))
                    else (next(iter(vaults_stat), ""))
                )
            payload: dict[str, Any] = {"status": "ok", "default_vault": def_vid, "vaults": vaults_stat}
            if self.gateway.instance_id:
                payload["instance_id"] = self.gateway.instance_id
            if self.gateway.fp:
                payload["fp"] = self.gateway.fp
            self._send_json(200, payload)
            return True

        is_mcp, vid, _ = self._match_mcp_route(path)
        if is_mcp:
            user = self._require_auth(vault_id=vid, path=path)
            if user is None:
                return True
            if vid and not user.can_access_vault(vid):
                self._send_json(403, {"error": f"Access denied to vault '{vid}'"})
                return True
            self._send_empty(405, {"Allow": "POST, DELETE"})
            return True

        if path == "/v1/whoami":
            user = self._require_auth(path=path)
            if user is None:
                return True
            tok_pol = self.gateway.tokens.get_token_llm_egress_policy(self.headers.get("Authorization") or "")
            self._send_json(
                200,
                {
                    "uid": user.uid,
                    "groups": list(user.groups),
                    "allowed_vaults": list(user.allowed_vaults),
                    "llm_egress_policy": tok_pol or "undeclared",
                },
            )
            return True

        if path == "/v1/vaults":
            user = self._require_auth(path=path)
            if user is None:
                return True
            tok_pol = self.gateway.tokens.get_token_llm_egress_policy(self.headers.get("Authorization") or "")
            with self.gateway._lock:
                items = list(self.gateway.services.items())
                def_vid = self.gateway.default_vault_id
            visible = []
            for vid, svc in items:
                if user.can_access_vault(vid):
                    st = svc.tool_status()
                    is_sens = bool(svc.cfg.sensitive)
                    eff_egress = resolve_effective_llm_egress(tok_pol, vault_sensitive=is_sens)
                    dp_raw = getattr(svc.cfg, "domain_profile", None)
                    dp = dict(dp_raw) if isinstance(dp_raw, dict) else {}
                    visible.append({
                        "id": vid,
                        "name": svc.cfg.name,
                        "layout": svc.cfg.layout,
                        "docs": st["docs"],
                        "source_bytes": int(st.get("source_bytes") or 0),
                        "workspace_bytes": int(st.get("workspace_bytes") or 0),
                        "sections": st["sections"],
                        "generation_id": st["generation_id"],
                        "sensitive": is_sens,
                        "llm_egress": eff_egress,
                        "domain_profile": dp,
                        "supports_search": True,
                    })
            eff_def = def_vid if (def_vid and user.can_access_vault(def_vid)) else (visible[0]["id"] if visible else "")
            self._send_json(200, {"default": eff_def, "vaults": visible})
            return True

        return False

    def try_gateway_delete(self, path: str) -> bool:
        is_mcp, vid, _ = self._match_mcp_route(path)
        if is_mcp:
            user = self._require_auth(vault_id=vid, path=path)
            if user is None:
                return True
            if vid and not user.can_access_vault(vid):
                self._send_json(403, {"error": f"Access denied to vault '{vid}'"})
                return True
            self._send_empty(200)
            return True
        return False

    def try_gateway_post(self, path: str) -> bool:
        if path == "/v1/pair/exchange":
            client_ip = self._client_ip()
            ip_ok, ip_reason = self.gateway.tokens.check_ip_access(client_ip)
            if not ip_ok:
                self._record_ip_activity(
                    client_ip=client_ip,
                    status="pending" if ip_reason == "pending" else "blocked",
                    path=path,
                )
                self._send_json(
                    403,
                    {"error": f"Forbidden: client IP '{client_ip}' is not allowed ({ip_reason})"},
                )
                return True
            body, err = self._read_json_body()
            if err is not None or not isinstance(body, dict):
                self._send_json(400, {"error": err or "JSON object body required"})
                return True
            if self.gateway.on_redeem_pairing is None:
                self._send_json(404, {"error": "Pairing exchange is not enabled on this gateway"})
                return True
            try:
                res = self.gateway.on_redeem_pairing(
                    str(body.get("otp_id") or ""),
                    str(body.get("otp_secret") or ""),
                    str(body.get("client_label") or "Paired Device"),
                )
            except ValueError as exc:
                self._send_json(403, {"error": str(exc)})
                return True
            rec = res.get("record") if isinstance(res, dict) else None
            self._record_ip_activity(
                client_ip=client_ip,
                status="allowed",
                uid=str(rec.get("uid") or "") if isinstance(rec, dict) else "",
                path=path,
            )
            self._send_json(200, res)
            return True

        is_mcp, mcp_vid, mcp_svc = self._match_mcp_route(path)
        if not is_mcp and path not in {"/v1/context", "/v1/read", "/v1/search"}:
            return False

        client_ip = self._client_ip()
        user = self._require_auth(vault_id=mcp_vid, path=path)
        if user is None:
            return True

        if is_mcp:
            if mcp_svc is None:
                self._send_json(404, {"error": f"Unknown vault in MCP route: {path}"})
                return True
            if not user.can_access_vault(mcp_vid):
                self._send_json(403, {"error": f"Access denied to vault '{mcp_vid}'"})
                return True
            body, err = self._read_json_body()
            if err is not None:
                status = 413 if "exceeds" in err else 400
                self._send_json(status, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": err}})
                return True
            if isinstance(body, list):
                responses = []
                for item in body:
                    r = handle_jsonrpc_message(mcp_svc, item, principal=user, slim_remote=True, client_ip=client_ip)
                    if r is not None:
                        responses.append(r)
                if not responses:
                    self._send_empty(202)
                else:
                    self._send_json(200, responses)
                return True
            if isinstance(body, dict):
                resp = handle_jsonrpc_message(mcp_svc, body, principal=user, slim_remote=True, client_ip=client_ip)
                if resp is None:
                    self._send_empty(202)
                else:
                    self._send_json(200, resp)
                return True
            self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
            return True

        # /v1/context, /v1/read, or /v1/search
        body, err = self._read_json_body()
        if err is not None or not isinstance(body, dict):
            self._send_json(400, {"error": err or "JSON object body required"})
            return True
        body = dict(body)
        body.pop("user", None)
        req_vid = str(body.pop("vault", "") or "").strip() or None
        vid, svc = self.gateway.resolve_vault_and_service(req_vid)
        if svc is None:
            self._send_json(404, {"error": f"Unknown vault '{req_vid}'"})
            return True
        if not user.can_access_vault(vid):
            self._send_json(403, {"error": f"Access denied to vault '{vid}'"})
            return True
        tok_pol = self.gateway.tokens.get_token_llm_egress_policy(self.headers.get("Authorization") or "")
        eff_egress = resolve_effective_llm_egress(tok_pol, vault_sensitive=bool(svc.cfg.sensitive))
        req_omit_q = bool(body.get("omit_query")) or (eff_egress == "only_local")
        t_call0 = time.perf_counter()
        if path == "/v1/context":
            out = svc.tool_context(body, principal=user)
            tool_name = "wiki_context"
        elif path == "/v1/search":
            out = svc.tool_search(body, principal=user)
            tool_name = "wiki_search"
        else:
            out = svc.tool_read(body, principal=user)
            tool_name = "wiki_read"
        call_elapsed_ms = round((time.perf_counter() - t_call0) * 1000.0, 2)
        status = 400 if "error" in out else 200
        if isinstance(out.get("error"), str) and "Access denied" in out["error"]:
            status = 403
        svc._record_telemetry(
            principal=user,
            tool=tool_name,
            args=body,
            out=out,
            elapsed_ms=float(out.get("elapsed_ms") or call_elapsed_ms),
            is_err=("error" in out),
            is_remote=True,
            client_ip=client_ip,
            force_omit_query=req_omit_q,
        )
        self._send_json(status, out)
        return True


def create_http_server(
    gateway: MultiVaultGateway,
    *,
    host: str = "127.0.0.1",
    port: int = 8090,
    allow_zero_tokens: bool = False,
) -> ThreadingHTTPServer:
    if not allow_zero_tokens and not gateway.tokens.has_any_token:
        raise ValueError("Refusing to start gateway with 0 configured tokens (set WCTX_TOKENS or --token-file)")

    class GatewayHandler(GatewayRoutesMixin, BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return  # Structured JSONL audit handles logging cleanly

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path.rstrip("/") or "/"
            if not self.try_gateway_get(path):
                self._send_json(404, {"error": f"Not found: {path}"})

        def do_DELETE(self) -> None:  # noqa: N802
            path = urlparse(self.path).path.rstrip("/") or "/"
            if not self.try_gateway_delete(path):
                self._send_json(404, {"error": f"Not found: {path}"})

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path.rstrip("/") or "/"
            if not self.try_gateway_post(path):
                self._send_json(404, {"error": f"Not found: {path}"})

    GatewayHandler.gateway = gateway
    return _HighBacklogHTTPServer((host, port), GatewayHandler)


def parse_vault_specs(specs: list[str]) -> dict[str, Path]:
    """Parse `--vault path` or `--vault id=path` arguments into `{vault_id: Path}`."""
    out: dict[str, Path] = {}
    for raw in specs:
        if "=" in raw:
            vid, p_str = raw.split("=", 1)
            vid_clean = vid.strip()
            p = Path(p_str.strip()).expanduser().resolve()
        else:
            p = Path(raw.strip()).expanduser().resolve()
            vid_clean = p.name or "default"
        if vid_clean in out:
            raise ValueError(f"Duplicate vault id '{vid_clean}'")
        out[vid_clean] = p
    return out


def selftest_gateway(vault_map: dict[str, Path | str]) -> int:
    import urllib.error
    import urllib.request

    reg = TokenRegistry(env_tokens="selftest:wctx_test_tok_123")
    gw = MultiVaultGateway(vault_map, tokens=reg)
    srv = create_http_server(gw, host="127.0.0.1", port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    hdrs = {"Authorization": "Bearer wctx_test_tok_123", "Content-Type": "application/json"}

    try:
        # 1. /healthz unauthenticated
        with urllib.request.urlopen(f"{base}/healthz", timeout=5) as r:
            assert r.status == 200
            assert json.loads(r.read())["status"] == "ok"

        # 2. Unauthenticated /mcp -> 401
        try:
            urllib.request.urlopen(f"{base}/mcp", timeout=5)
            raise AssertionError("Expected 401")
        except urllib.error.HTTPError as e:
            e.close()
            assert e.code == 401

        # 3. GET /mcp -> 405 Method Not Allowed
        try:
            req_get = urllib.request.Request(f"{base}/mcp", headers=hdrs, method="GET")
            urllib.request.urlopen(req_get, timeout=5)
            raise AssertionError("Expected 405")
        except urllib.error.HTTPError as e:
            e.close()
            assert e.code == 405

        # 4. Notification -> 202 Accepted
        req_notif = urllib.request.Request(
            f"{base}/mcp",
            data=json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode(),
            headers=hdrs,
            method="POST",
        )
        with urllib.request.urlopen(req_notif, timeout=5) as r:
            assert r.status == 202

        # 5. tools/list -> 3 slim remote tools
        req_tools = urllib.request.Request(
            f"{base}/mcp",
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(),
            headers=hdrs,
            method="POST",
        )
        with urllib.request.urlopen(req_tools, timeout=5) as r:
            tools = [x["name"] for x in json.loads(r.read())["result"]["tools"]]
            assert {"wiki_context", "wiki_read", "wiki_list", "wiki_inspect_visual"}.issubset(set(tools))

        print(f"gateway selftest: OK (port={port}, vaults={list(gw.services)}, tools={tools})")
        return 0
    finally:
        srv.shutdown()
        srv.server_close()
        gw.close()
