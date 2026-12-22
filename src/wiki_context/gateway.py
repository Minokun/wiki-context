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

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import select
import socket
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import parse_qs, urlparse

from . import __version__
from .config import VaultConfig, compute_vault_policy_key, is_private_vault
from .context import PrefixACLPolicy, Principal
from .mcp_server import KBService, handle_jsonrpc_message
from .search import IndexUnavailableError
from .telemetry import apply_secret_scrub
from .time_utils import iso_shanghai, parse_iso_shanghai

if TYPE_CHECKING:
    from .telemetry import TelemetryStore

MAX_HTTP_BODY_BYTES = 1 * 1024 * 1024
MAX_VISUAL_IMAGE_BYTES = 4 * 1024 * 1024
MAX_VISUAL_JSON_BYTES = 6 * 1024 * 1024
MAX_VISUAL_META_HEADER_BYTES = 4096
VALID_LLM_EGRESS_POLICIES = frozenset({"allow", "only_local", "forbid"})
RESTRICTED_EGRESS = frozenset({"only_local", "forbid"})
_EGRESS_PRECEDENCE = {"allow": 0, "": 0, "undeclared": 1, "only_local": 2, "forbid": 3}
VALID_TOKEN_SCOPES = frozenset({"kb:context", "kb:ask", "kb:remote_proxy", "memory:read", "memory:write"})
_TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def _is_lan_client_ip(raw_ip: str) -> bool:
    """True only for loopback, RFC1918 private LAN, or Tailscale CGNAT addresses."""
    s = str(raw_ip or "").strip().split("%", 1)[0]
    if not s:
        return False
    try:
        ip = ipaddress.ip_address(s)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return False
    if ip.is_loopback:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        return bool(ip.is_private or ip in _TAILSCALE_CGNAT)
    return bool(ip.is_private)
DEFAULT_FILE_TOKEN_SCOPES: tuple[str, ...] = ("kb:context",)
DEFAULT_ENV_TOKEN_SCOPES: tuple[str, ...] = ("kb:context", "kb:ask")


def normalize_token_scopes(
    raw: Any,
    *,
    default: tuple[str, ...] = DEFAULT_FILE_TOKEN_SCOPES,
) -> tuple[str, ...]:
    """Normalize token capability scopes; preserves `default` only when `raw is None`."""
    if raw is None:
        return default
    if isinstance(raw, str):
        items: list[Any] = [part for part in raw.split(",")]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = list(raw)
    else:
        return ()
    out: list[str] = []
    for item in items:
        sc = str(item or "").strip()
        if sc in VALID_TOKEN_SCOPES and sc not in out:
            out.append(sc)
    return tuple(out)


def normalize_llm_egress_policy(raw: Any) -> str:
    """Normalize optional provider LLM egress policy; returns '' when undeclared."""
    s = str(raw or "").strip().lower()
    return s if s in VALID_LLM_EGRESS_POLICIES else ""


def resolve_vault_llm_egress(vault_llm_egress: str, *, vault_sensitive: bool) -> str:
    """Resolve vault-level LLM egress policy independent of caller token policy."""
    norm = normalize_llm_egress_policy(vault_llm_egress)
    if norm == "forbid":
        return "forbid"
    if vault_sensitive or norm == "only_local":
        return "only_local"
    return "allow"


def merge_llm_egress(*policies: str, vault_sensitive: bool = False) -> str:
    """Merge egress policies using strict precedence: forbid > only_local > undeclared > allow."""
    best = "only_local" if vault_sensitive else "allow"
    best_rank = _EGRESS_PRECEDENCE[best]
    for raw in policies:
        p = str(raw or "").strip().lower()
        if not p:
            continue
        if p not in _EGRESS_PRECEDENCE:
            p = "undeclared"
        r = _EGRESS_PRECEDENCE[p]
        if r > best_rank:
            best = p
            best_rank = r
    return best


def resolve_effective_llm_egress(
    token_policy: str,
    *,
    vault_sensitive: bool,
    vault_llm_egress: str = "",
) -> str:
    """Resolve authoritative effective egress value on the gateway.

    Preserves legacy behavior when ``vault_llm_egress`` is empty. When declared,
    enforces strict precedence across token policy, vault policy, and sensitivity.
    """
    t_norm = normalize_llm_egress_policy(token_policy)
    v_norm = normalize_llm_egress_policy(vault_llm_egress)
    if t_norm == "forbid" or v_norm == "forbid":
        return "forbid"
    if vault_sensitive or t_norm == "only_local" or v_norm == "only_local":
        return "only_local"
    if v_norm == "allow":
        return "allow" if t_norm == "allow" else "undeclared"
    if t_norm == "allow":
        return "allow"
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


_PROXY_FORWARDING_HEADERS = (
    "X-Forwarded-For",
    "X-Real-IP",
    "Forwarded",
    "X-Forwarded-Proto",
    "X-Forwarded-Host",
)


def is_direct_loopback_request(handler: Any) -> bool:
    """Return True only when TCP peer AND resolved client IP are loopback with zero forwarding headers."""
    addr = getattr(handler, "client_address", None)
    peer_raw = addr[0] if (isinstance(addr, (tuple, list)) and len(addr) >= 1) else ""
    peer = normalize_client_ip(str(peer_raw or ""))
    if not is_loopback_ip(peer):
        return False
    headers = getattr(handler, "headers", None)
    if headers is not None:
        if hasattr(headers, "keys"):
            present = {str(k).lower() for k in headers.keys()}
            for hdr in _PROXY_FORWARDING_HEADERS:
                if hdr.lower() in present:
                    return False
        else:
            for hdr in _PROXY_FORWARDING_HEADERS:
                if headers.get(hdr) is not None:
                    return False
    client_ip_fn = getattr(handler, "_client_ip", None)
    if callable(client_ip_fn):
        return is_loopback_ip(client_ip_fn())
    return True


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
        self._env_meta: dict[str, dict[str, Any]] = {}
        self._file_path = Path(token_file).expanduser().resolve() if token_file else None
        self._file_mtime_ns: int | None = None
        self._file_entries: list[tuple[str, Principal, float | None, bool]] = []
        self._token_meta: dict[str, dict[str, Any]] = {}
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
                tok_sha = _sha256_hex(sec_clean)
                self._env_entries.append((tok_sha, Principal(uid=uid_clean, groups=("all",)), None, False))
                self._env_meta[tok_sha] = {
                    "llm_egress_policy": "",
                    "scopes": DEFAULT_ENV_TOKEN_SCOPES,
                }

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
            token_meta: dict[str, dict[str, Any]] = {}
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
                    if isinstance(raw_av, list):
                        cleaned_av = tuple(str(v).strip() for v in raw_av if str(v).strip())
                        allowed_vaults = cleaned_av if cleaned_av else ()
                    elif raw_av is None:
                        allowed_vaults = ("*",)
                    else:
                        allowed_vaults = ()
                    tok_sha = str(row.get("token_sha256") or "").strip().lower()
                    if not tok_sha and row.get("token"):
                        tok_sha = _sha256_hex(str(row["token"]))
                    exp_epoch = parse_expires_epoch(row.get("expires_at"))
                    egress_pol = normalize_llm_egress_policy(row.get("llm_egress_policy"))
                    scopes = normalize_token_scopes(row.get("scopes"), default=DEFAULT_FILE_TOKEN_SCOPES)
                    if len(tok_sha) == 64:
                        entries.append((
                            tok_sha,
                            Principal(uid=uid, groups=groups, allowed_vaults=allowed_vaults),
                            exp_epoch,
                            disabled,
                        ))
                        token_meta.setdefault(tok_sha, {"llm_egress_policy": egress_pol, "scopes": scopes})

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

    def get_token_scopes(self, auth_header: str) -> tuple[str, ...]:
        """Return declared capability scopes for the Bearer token."""
        if not auth_header or not auth_header.lower().startswith("bearer "):
            return ()
        raw_token = auth_header[7:].strip()
        if not raw_token:
            return ()
        self._reload_file_if_needed()
        cand_hash = _sha256_hex(raw_token)
        with self._lock:
            for digest, _, _, _ in self._env_entries:
                if hmac.compare_digest(cand_hash, digest):
                    meta = self._env_meta.get(digest)
                    sc = meta.get("scopes") if isinstance(meta, dict) else None
                    return tuple(sc) if isinstance(sc, tuple) else DEFAULT_ENV_TOKEN_SCOPES
            meta = self._token_meta.get(cand_hash)
            if isinstance(meta, dict) and isinstance(meta.get("scopes"), tuple):
                return meta["scopes"]
            return DEFAULT_FILE_TOKEN_SCOPES

    def token_has_scope(self, auth_header: str, scope: str) -> bool:
        return scope in self.get_token_scopes(auth_header)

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
        ask_manager: Any = None,
        pair_request_manager: Any = None,
        memory_engine: Any = None,
        enforce_sensitive_env: bool = True,
        config_dir: Path | str | None = None,
        watch_console_file: bool = False,
    ):
        if not vault_map and not allow_empty_vaults:
            raise ValueError("At least one vault must be configured for MultiVaultGateway")
        self.tokens = tokens
        self.telemetry = telemetry
        self.instance_id = instance_id
        self.fp = fp
        self.on_redeem_pairing = on_redeem_pairing
        self.ask_manager = ask_manager
        self.pair_request_manager = pair_request_manager
        self.memory_engine = memory_engine
        self._enforce_sensitive_env = bool(enforce_sensitive_env)
        self.config_dir: Path | None = Path(config_dir).expanduser().resolve() if config_dir else None
        self._watch_console_file = bool(watch_console_file and self.config_dir is not None)
        self._console_sig: tuple[int, int, int] | None = None
        self._console_retry_after: float = 0.0
        self._visual_sem = threading.BoundedSemaphore(2)
        self._lock = threading.RLock()
        self.services: dict[str, KBService] = {}
        self._policy_keys: dict[str, tuple[int, int, int, str]] = {}
        self._in_flight: dict[int, int] = {}
        self._pending_close: dict[int, KBService] = {}
        self.default_vault_id: str = ""
        for vid, vpath in vault_map.items():
            self.upsert_vault(vid, vpath)
        if self._watch_console_file and self.config_dir is not None:
            self._console_sig = self._stat_console_sig(self.config_dir / "console.json")

    def get_effective_vault_config(self, vault_id: str, svc: KBService) -> VaultConfig:
        del vault_id
        return VaultConfig.load(svc.vault, strict=True)

    def is_service_private(self, vault_id: str, svc: KBService) -> bool:
        try:
            live_cfg = self.get_effective_vault_config(vault_id, svc)
        except Exception:
            return True
        return is_private_vault(live_cfg, vault_id=vault_id, config_dir=self.config_dir)

    def is_vault_id_private(self, vault_id: str) -> bool:
        with self._lock:
            svc = self.services.get(vault_id)
        if svc is not None:
            return self.is_service_private(vault_id, svc)
        from .memory import is_vault_private

        return bool(is_vault_private(vault_id, config_dir=self.config_dir))

    def _build_policy(self, vpath: Path | str) -> PrefixACLPolicy:
        vcfg = VaultConfig.load(vpath)

        def _rules() -> dict[str, dict[str, list[str]]]:
            merged = dict(vcfg.acl_rules)
            merged.update(self.tokens.acl_rules)
            return merged

        return PrefixACLPolicy(_rules, allow_when_unconfigured=True)

    @staticmethod
    def _stat_console_sig(console_file: Path) -> tuple[int, int, int] | None:
        try:
            st = os.lstat(console_file)
            return (int(st.st_mtime_ns), int(st.st_size), int(st.st_ino))
        except OSError:
            return None

    def _retire_service_locked(self, old: KBService | None) -> KBService | None:
        if old is None:
            return None
        oid = id(old)
        if self._in_flight.get(oid, 0) > 0:
            self._pending_close[oid] = old
            return None
        self._pending_close.pop(oid, None)
        return old

    def reload_vaults_if_needed(self) -> bool:
        """Hot-reload registered local vaults from `console.json` when watching is enabled."""
        if not self._watch_console_file or self.config_dir is None:
            return False
        console_file = self.config_dir / "console.json"
        sig = self._stat_console_sig(console_file)
        if sig is None:
            return False
        now = time.monotonic()
        if sig == self._console_sig and (self._console_retry_after == 0.0 or now < self._console_retry_after):
            return False
        with self._lock:
            now = time.monotonic()
            sig = self._stat_console_sig(console_file)
            if sig is None:
                return False
            if sig == self._console_sig and (self._console_retry_after == 0.0 or now < self._console_retry_after):
                return False
            try:
                data = json.loads(console_file.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    return False
                raw_vaults = data.get("vaults") or []
                if not isinstance(raw_vaults, list):
                    return False
            except (OSError, ValueError):
                # Keep LKG services intact on transient read / half-written / invalid JSON
                return False

            desired: dict[str, Path] = {}
            for item in raw_vaults:
                if not isinstance(item, dict) or item.get("kind") == "remote":
                    continue
                vid = str(item.get("id") or "").strip().strip("/")
                raw_p = str(item.get("path") or "").strip()
                if not vid or not raw_p:
                    continue
                try:
                    vpath = Path(raw_p).expanduser().resolve()
                except OSError:
                    continue
                if vpath.is_dir():
                    desired[vid] = vpath

            changed = False
            had_error = False
            for vid, vpath in desired.items():
                try:
                    old_svc = self.services.get(vid)
                    new_svc = self.upsert_vault(vid, vpath)
                    if new_svc is not old_svc:
                        changed = True
                except Exception:
                    had_error = True

            for vid in list(self.services.keys()):
                if vid not in desired:
                    if self.remove_vault(vid):
                        changed = True

            self._console_sig = sig
            self._console_retry_after = (time.monotonic() + 2.0) if had_error else 0.0
            return changed

    def upsert_vault(self, vault_id: str, vault_path: Path | str) -> KBService:
        clean_id = vault_id.strip().strip("/")
        if not clean_id:
            raise ValueError("vault_id cannot be empty")
        cfg = VaultConfig.load(vault_path)
        pkey = compute_vault_policy_key(vault_path, cfg)
        with self._lock:
            existing = self.services.get(clean_id)
            if (
                existing is not None
                and self._policy_keys.get(clean_id) == pkey
                and existing.vault == cfg.root
            ):
                if not self.default_vault_id or self.default_vault_id not in self.services:
                    self.default_vault_id = clean_id
                return existing
        svc = KBService(
            vault_path,
            cfg=cfg,
            policy=self._build_policy(vault_path),
            telemetry=self.telemetry,
            telemetry_vault_id=clean_id,
            telemetry_mode="http",
            enforce_sensitive_env=self._enforce_sensitive_env,
            config_dir=self.config_dir,
        )
        to_close: KBService | None = None
        with self._lock:
            old = self.services.get(clean_id)
            self.services[clean_id] = svc
            self._policy_keys[clean_id] = pkey
            if not self.default_vault_id or self.default_vault_id not in self.services:
                self.default_vault_id = clean_id
            to_close = self._retire_service_locked(old)
        if to_close is not None:
            to_close.close()
        return svc

    def remove_vault(self, vault_id: str) -> bool:
        clean_id = vault_id.strip().strip("/")
        to_close: KBService | None = None
        removed = False
        with self._lock:
            old = self.services.pop(clean_id, None)
            self._policy_keys.pop(clean_id, None)
            if self.default_vault_id == clean_id:
                self.default_vault_id = next(iter(self.services), "")
            if old is not None:
                removed = True
                to_close = self._retire_service_locked(old)
        if to_close is not None:
            to_close.close()
        return removed

    @contextmanager
    def checkout_service(self, vault_id: str | None) -> Iterator[tuple[str, KBService | None]]:
        """Resolve a vault service and pin it against concurrent hot-reload close until exit."""
        self.reload_vaults_if_needed()
        with self._lock:
            vid = vault_id if vault_id else self.default_vault_id
            if not vid:
                svc = None
            else:
                svc = self.services.get(vid)
            oid = id(svc) if svc is not None else 0
            if svc is not None:
                self._in_flight[oid] = self._in_flight.get(oid, 0) + 1
        try:
            yield (vid if vid else ""), svc
        finally:
            if svc is not None:
                to_close: KBService | None = None
                with self._lock:
                    rem = self._in_flight.get(oid, 1) - 1
                    if rem <= 0:
                        self._in_flight.pop(oid, None)
                        to_close = self._pending_close.pop(oid, None)
                    else:
                        self._in_flight[oid] = rem
                if to_close is not None:
                    to_close.close()

    def close(self) -> None:
        if self.ask_manager is not None:
            try:
                self.ask_manager.close()
            except Exception:
                pass
        with self._lock:
            svcs = list(self.services.values())
            pending = list(self._pending_close.values())
            self.services.clear()
            self._pending_close.clear()
            self._in_flight.clear()
        seen_ids: set[int] = set()
        for svc in (*svcs, *pending):
            sid = id(svc)
            if sid in seen_ids:
                continue
            seen_ids.add(sid)
            svc.close()

    def resolve_vault_and_service(self, vault_id: str | None) -> tuple[str, KBService | None]:
        self.reload_vaults_if_needed()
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

    def _send_bytes(
        self,
        status: int,
        data: bytes,
        *,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        try:
            self.send_response(status)  # type: ignore[attr-defined]
            self.send_header("Content-Type", content_type)  # type: ignore[attr-defined]
            self.send_header("Content-Length", str(len(data)))  # type: ignore[attr-defined]
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)  # type: ignore[attr-defined]
            self.end_headers()  # type: ignore[attr-defined]
            self.wfile.write(data)  # type: ignore[attr-defined]
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True

    def _is_client_closed(self) -> bool:
        try:
            conn = getattr(self, "connection", None)
            if conn is None:
                return False
            r, _, _ = select.select([conn], [], [], 0.0)
            if r:
                peek = conn.recv(1, socket.MSG_PEEK)
                if peek == b"":
                    return True
        except OSError:
            return True
        return False

    def _send_sse_headers(self) -> None:
        self.send_response(200)  # type: ignore[attr-defined]
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")  # type: ignore[attr-defined]
        self.send_header("Cache-Control", "no-cache, no-transform")  # type: ignore[attr-defined]
        self.send_header("X-Accel-Buffering", "no")  # type: ignore[attr-defined]
        self.send_header("Connection", "close")  # type: ignore[attr-defined]
        self.end_headers()  # type: ignore[attr-defined]
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # type: ignore[attr-defined]
        except OSError:
            pass
        self.close_connection = True

    def _write_sse_event(self, seq_id: int, ev_name: str, payload: dict[str, Any] | None) -> None:
        if ev_name == "ping":
            self.wfile.write(b": ping\n\n")  # type: ignore[attr-defined]
            self.wfile.flush()  # type: ignore[attr-defined]
            return
        data_s = json.dumps(payload or {}, ensure_ascii=False)
        raw = f"id: {seq_id}\nevent: {ev_name}\ndata: {data_s}\n\n".encode("utf-8")
        self.wfile.write(raw)  # type: ignore[attr-defined]
        self.wfile.flush()  # type: ignore[attr-defined]

    def _require_scope(self, auth_header: str, scope: str, *, spoken_hint: str = "") -> bool:
        if self.gateway.tokens.token_has_scope(auth_header, scope):
            return True
        self._send_json(
            403,
            {
                "code": "SCOPE_REQUIRED",
                "error": f"Token lacks required scope '{scope}'",
                "spoken_hint": spoken_hint or "当前令牌没有此操作权限。",
            },
        )
        return False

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

    def _is_direct_loopback_request(self) -> bool:
        return is_direct_loopback_request(self)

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
        direct_loopback = self._is_direct_loopback_request()
        if path == "/healthz":
            self.gateway.reload_vaults_if_needed()
            auth_hdr = self.headers.get("Authorization") or ""
            user = self.gateway.tokens.authenticate(auth_hdr) if auth_hdr else None
            vaults_stat = {}
            def_vid = ""
            if user is not None:
                with self.gateway._lock:
                    items = list(self.gateway.services.items())
                    raw_def = self.gateway.default_vault_id
                for vid, svc in items:
                    if not user.can_access_vault(vid):
                        continue
                    if not direct_loopback and self.gateway.is_service_private(vid, svc):
                        continue
                    try:
                        st = svc.tool_status()
                    except IndexUnavailableError:
                        continue
                    vaults_stat[vid] = {
                        "name": svc.cfg.name,
                        "generation_id": st["generation_id"],
                        "generated_at": str(st.get("generated_at") or ""),
                        "docs": st["docs"],
                        "source_bytes": int(st.get("source_bytes") or 0),
                        "workspace_bytes": int(st.get("workspace_bytes") or 0),
                        "sections": st["sections"],
                    }
                def_vid = (
                    raw_def
                    if (raw_def and raw_def in vaults_stat)
                    else (next(iter(vaults_stat), ""))
                )
            payload: dict[str, Any] = {"status": "ok", "default_vault": def_vid, "vaults": vaults_stat}
            if self.gateway.instance_id:
                payload["instance_id"] = self.gateway.instance_id
            if self.gateway.fp:
                payload["fp"] = self.gateway.fp
            self._send_json(200, payload)
            return True

        is_mcp, vid, mcp_svc = self._match_mcp_route(path)
        if is_mcp:
            user = self._require_auth(vault_id=vid, path=path)
            if user is None:
                return True
            if vid and not user.can_access_vault(vid):
                self._send_json(403, {"error": f"Access denied to vault '{vid}'"})
                return True
            if not direct_loopback and mcp_svc is not None and self.gateway.is_service_private(vid, mcp_svc):
                self._send_json(
                    403,
                    {
                        "code": "PRIVATE_LOCAL_ONLY",
                        "error": f"Vault '{vid}' is restricted to direct loopback access",
                    },
                )
                return True
            self._send_empty(405, {"Allow": "POST, DELETE"})
            return True

        if path == "/v1/whoami":
            user = self._require_auth(path=path)
            if user is None:
                return True
            auth_hdr = self.headers.get("Authorization") or ""  # type: ignore[attr-defined]
            tok_pol = self.gateway.tokens.get_token_llm_egress_policy(auth_hdr)
            tok_scopes = list(self.gateway.tokens.get_token_scopes(auth_hdr))
            self._send_json(
                200,
                {
                    "uid": user.uid,
                    "groups": list(user.groups),
                    "allowed_vaults": list(user.allowed_vaults),
                    "scopes": tok_scopes,
                    "llm_egress_policy": tok_pol or "undeclared",
                },
            )
            return True

        if path == "/v1/vaults":
            self.gateway.reload_vaults_if_needed()
            user = self._require_auth(path=path)
            if user is None:
                return True
            tok_pol = self.gateway.tokens.get_token_llm_egress_policy(self.headers.get("Authorization") or "")
            with self.gateway._lock:
                items = list(self.gateway.services.items())
                def_vid = self.gateway.default_vault_id
            visible = []
            for vid, svc in items:
                if not user.can_access_vault(vid):
                    continue
                is_sens = self.gateway.is_service_private(vid, svc)
                if is_sens and not direct_loopback:
                    continue
                try:
                    live_cfg = self.gateway.get_effective_vault_config(vid, svc)
                except Exception:
                    continue
                try:
                    st = svc.tool_status()
                except IndexUnavailableError:
                    continue
                v_egress = resolve_vault_llm_egress(live_cfg.llm_egress, vault_sensitive=is_sens)
                eff_egress = resolve_effective_llm_egress(
                    tok_pol,
                    vault_sensitive=is_sens,
                    vault_llm_egress=live_cfg.llm_egress,
                )
                dp_raw = getattr(live_cfg, "domain_profile", None)
                dp = dict(dp_raw) if isinstance(dp_raw, dict) else {}
                visible.append({
                    "id": vid,
                    "name": live_cfg.name,
                    "layout": live_cfg.layout,
                    "docs": st["docs"],
                    "source_bytes": int(st.get("source_bytes") or 0),
                    "workspace_bytes": int(st.get("workspace_bytes") or 0),
                    "sections": st["sections"],
                    "generation_id": st["generation_id"],
                    "generated_at": str(st.get("generated_at") or ""),
                    "sensitive": is_sens,
                    "vault_llm_egress": v_egress,
                    "llm_egress": eff_egress,
                    "domain_profile": dp,
                    "supports_search": True,
                    "supports_list": True,
                    "supports_visual": True,
                })
            visible_ids = {v["id"] for v in visible}
            eff_def = def_vid if (def_vid and def_vid in visible_ids) else (visible[0]["id"] if visible else "")
            self._send_json(200, {"default": eff_def, "vaults": visible})
            return True

        if path == "/v1/capabilities":
            self.gateway.reload_vaults_if_needed()
            user = self._require_auth(path=path)
            if user is None:
                return True
            auth_hdr = self.headers.get("Authorization") or ""  # type: ignore[attr-defined]
            tok_pol = self.gateway.tokens.get_token_llm_egress_policy(auth_hdr)
            tok_scopes = list(self.gateway.tokens.get_token_scopes(auth_hdr))
            has_remote = "kb:remote_proxy" in tok_scopes
            has_ask = "kb:ask" in tok_scopes
            has_mem_read = "memory:read" in tok_scopes
            has_mem_write = "memory:write" in tok_scopes
            mem_engine = getattr(self.gateway, "memory_engine", None)
            pair_mgr = getattr(self.gateway, "pair_request_manager", None)
            mgr = getattr(self.gateway, "ask_manager", None)
            if mgr is not None:
                ask_ready, _ = mgr.is_ask_ready()
                vaults = mgr.list_visible_vaults(
                    user,
                    token_egress_policy=tok_pol,
                    has_remote_scope=has_remote,
                    is_direct_loopback=direct_loopback,
                )
                limits = {
                    "max_ask_inflight": mgr.max_inflight,
                    "default_sync_deadline_ms": 6000,
                    "job_ttl_sec": int(mgr.job_ttl_sec),
                    "max_jobs_per_principal": mgr.max_jobs_per_principal,
                }
            else:
                ask_ready = False
                limits = {
                    "max_ask_inflight": 0,
                    "default_sync_deadline_ms": 6000,
                    "job_ttl_sec": 600,
                    "max_jobs_per_principal": 0,
                }
                with self.gateway._lock:
                    items = list(self.gateway.services.items())
                vaults = []
                for vid, svc in items:
                    if not user.can_access_vault(vid):
                        continue
                    is_sens = self.gateway.is_service_private(vid, svc)
                    if is_sens and not direct_loopback:
                        continue
                    try:
                        live_cfg = self.gateway.get_effective_vault_config(vid, svc)
                    except Exception:
                        continue
                    try:
                        st = svc.tool_status()
                    except IndexUnavailableError:
                        continue
                    v_egress = resolve_vault_llm_egress(live_cfg.llm_egress, vault_sensitive=is_sens)
                    eff_egress = resolve_effective_llm_egress(
                        tok_pol,
                        vault_sensitive=is_sens,
                        vault_llm_egress=live_cfg.llm_egress,
                    )
                    dp_raw = getattr(live_cfg, "domain_profile", None)
                    vaults.append({
                        "id": vid,
                        "name": live_cfg.name,
                        "kind": "local",
                        "layout": live_cfg.layout,
                        "docs": st["docs"],
                        "sections": st["sections"],
                        "generation_id": st["generation_id"],
                        "sensitive": is_sens,
                        "vault_llm_egress": v_egress,
                        "llm_egress": eff_egress,
                        "domain_profile": dict(dp_raw) if isinstance(dp_raw, dict) else {},
                        "supports_search": True,
                        "supports_list": True,
                        "supports_visual": True,
                    })
            self._send_json(
                200,
                {
                    "protocol_version": "1.0",
                    "engine_version": __version__,
                    "instance_id": self.gateway.instance_id,
                    "fp": self.gateway.fp,
                    "features": {
                        "context": True,
                        "multi_vault_context": mgr is not None,
                        "ask": bool(mgr is not None and has_ask),
                        "ask_ready": bool(ask_ready and has_ask),
                        "jobs": bool(mgr is not None and has_ask),
                        "async_handoff": bool(mgr is not None and has_ask),
                        "remote_proxy": bool(mgr is not None and has_remote),
                        "thinking_modes": ["auto", "fast", "think", "deep"],
                        "voice_profile": True,
                    },
                    "memory": {
                        "enabled": mem_engine is not None,
                        "read": bool(mem_engine is not None and has_mem_read),
                        "write": bool(mem_engine is not None and has_mem_write),
                    },
                    "pairing": {
                        "device_request": pair_mgr is not None,
                    },
                    "limits": limits,
                    "principal": {
                        "uid": user.uid,
                        "groups": list(user.groups),
                        "allowed_vaults": list(user.allowed_vaults),
                        "scopes": tok_scopes,
                        "llm_egress_policy": tok_pol or "undeclared",
                    },
                    "vaults": vaults,
                },
            )
            return True

        if path.startswith("/v1/pair/status/"):
            client_ip = self._client_ip()
            if not _is_lan_client_ip(client_ip):
                self._send_json(403, {"error": f"Forbidden: pairing status only allowed from LAN (got '{client_ip}')"})
                return True
            pair_mgr = getattr(self.gateway, "pair_request_manager", None)
            if pair_mgr is None:
                self._send_json(404, {"error": "Device pairing request API is not enabled"})
                return True
            req_id = path[len("/v1/pair/status/"):].strip("/")
            poll_secret = str(self.headers.get("X-Wctx-Poll-Secret") or "").strip()  # type: ignore[attr-defined]
            try:
                st_res = pair_mgr.poll_status(req_id, poll_secret)
            except KeyError as exc:
                self._send_json(404, {"error": str(exc)})
                return True
            except PermissionError as exc:
                self._send_json(403, {"error": str(exc)})
                return True
            self._send_json(200, st_res)
            return True

        if path.startswith("/v1/jobs/"):
            user = self._require_auth(path=path)
            if user is None:
                return True
            auth_hdr = self.headers.get("Authorization") or ""  # type: ignore[attr-defined]
            if not self._require_scope(auth_hdr, "kb:ask"):
                return True
            mgr = getattr(self.gateway, "ask_manager", None)
            if mgr is None:
                self._send_json(404, {"error": "Job API is not enabled on this gateway"})
                return True
            rest = path[len("/v1/jobs/") :]
            if rest.endswith("/events"):
                job_id = rest[: -len("/events")].strip("/")
                job = mgr.get_job(job_id, owner_uid=user.uid) if job_id else None
                if job is None:
                    self._send_json(404, {"code": "JOB_NOT_FOUND", "error": f"Unknown job '{job_id}'"})
                    return True
                job_is_private = bool(getattr(job, "has_private_vault", False)) or any(
                    self.gateway.is_vault_id_private(v) for v in getattr(job, "vault_ids", ())
                )
                if job_is_private and not direct_loopback:
                    self._send_json(
                        403,
                        {
                            "code": "PRIVATE_LOCAL_ONLY",
                            "error": f"Job '{job_id}' references a private local-only vault",
                        },
                    )
                    return True
                qs = parse_qs(urlparse(getattr(self, "path", "")).query)
                raw_last_id = (
                    self.headers.get("Last-Event-ID")  # type: ignore[attr-defined]
                    or (qs.get("after_seq", ["0"])[0])
                    or "0"
                )
                try:
                    after_seq = max(0, int(str(raw_last_id).strip()))
                except ValueError:
                    after_seq = 0
                try:
                    self._send_sse_headers()
                    for seq_id, ev_name, payload in job.iter_events(
                        after_seq=after_seq,
                        ping_interval=1.0,
                        check_closed=self._is_client_closed,
                    ):
                        self._write_sse_event(seq_id, ev_name, payload)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    self.close_connection = True
                return True
            job_id = rest.strip("/")
            if "/" in job_id or not job_id:
                return False
            job = mgr.get_job(job_id, owner_uid=user.uid)
            if job is None:
                self._send_json(404, {"code": "JOB_NOT_FOUND", "error": f"Unknown job '{job_id}'"})
                return True
            job_is_private = bool(getattr(job, "has_private_vault", False)) or any(
                self.gateway.is_vault_id_private(v) for v in getattr(job, "vault_ids", ())
            )
            if job_is_private and not direct_loopback:
                self._send_json(
                    403,
                    {
                        "code": "PRIVATE_LOCAL_ONLY",
                        "error": f"Job '{job_id}' references a private local-only vault",
                    },
                )
                return True
            self._send_json(200, job.snapshot())
            return True

        return False

    def try_gateway_delete(self, path: str) -> bool:
        direct_loopback = self._is_direct_loopback_request()
        if path.startswith("/v1/jobs/"):
            user = self._require_auth(path=path)
            if user is None:
                return True
            auth_hdr = self.headers.get("Authorization") or ""  # type: ignore[attr-defined]
            if not self._require_scope(auth_hdr, "kb:ask"):
                return True
            mgr = getattr(self.gateway, "ask_manager", None)
            if mgr is None:
                self._send_json(404, {"error": "Job API is not enabled on this gateway"})
                return True
            job_id = path[len("/v1/jobs/") :].strip("/")
            if "/" in job_id or not job_id:
                return False
            job = mgr.get_job(job_id, owner_uid=user.uid)
            if job is None:
                self._send_json(404, {"code": "JOB_NOT_FOUND", "error": f"Unknown job '{job_id}'"})
                return True
            job_is_private = bool(getattr(job, "has_private_vault", False)) or any(
                self.gateway.is_vault_id_private(v) for v in getattr(job, "vault_ids", ())
            )
            if job_is_private and not direct_loopback:
                self._send_json(
                    403,
                    {
                        "code": "PRIVATE_LOCAL_ONLY",
                        "error": f"Job '{job_id}' references a private local-only vault",
                    },
                )
                return True
            job = mgr.cancel_job(job_id, owner_uid=user.uid)
            if job is None:
                self._send_json(404, {"code": "JOB_NOT_FOUND", "error": f"Unknown job '{job_id}'"})
                return True
            self._send_json(200, {"job_id": job.job_id, "status": job.status})
            return True

        is_mcp, vid, mcp_svc = self._match_mcp_route(path)
        if is_mcp:
            user = self._require_auth(vault_id=vid, path=path)
            if user is None:
                return True
            if vid and not user.can_access_vault(vid):
                self._send_json(403, {"error": f"Access denied to vault '{vid}'"})
                return True
            if not direct_loopback and mcp_svc is not None and self.gateway.is_service_private(vid, mcp_svc):
                self._send_json(
                    403,
                    {
                        "code": "PRIVATE_LOCAL_ONLY",
                        "error": f"Vault '{vid}' is restricted to direct loopback access",
                    },
                )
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

        if path == "/v1/pair/request":
            client_ip = self._client_ip()
            if not _is_lan_client_ip(client_ip):
                self._send_json(403, {"error": f"Forbidden: pairing request only allowed from LAN (got '{client_ip}')"})
                return True
            pair_mgr = getattr(self.gateway, "pair_request_manager", None)
            if pair_mgr is None:
                self._send_json(404, {"error": "Device pairing request API is not enabled"})
                return True
            body, err = self._read_json_body()
            if err is not None or not isinstance(body, dict):
                self._send_json(400, {"error": err or "JSON object body required"})
                return True
            try:
                created = pair_mgr.create_request(
                    device_id=str(body.get("device_id") or ""),
                    device_name=str(body.get("device_name") or ""),
                    client_ip=client_ip,
                    requested_scopes=body.get("scopes") if isinstance(body.get("scopes"), list) else None,
                )
            except RuntimeError as exc:
                self._send_json(429, {"error": str(exc)})
                return True
            self._send_json(
                201,
                {
                    **created,
                    "host": socket.gethostname(),
                    "instance_id": self.gateway.instance_id,
                    "fp": self.gateway.fp,
                },
            )
            return True

        is_mcp, mcp_vid, mcp_svc = self._match_mcp_route(path)
        if not is_mcp and path not in {
            "/v1/context",
            "/v1/read",
            "/v1/search",
            "/v1/list",
            "/v1/visual",
            "/v1/ask",
            "/v1/memory/recall",
            "/v1/memory/save",
        }:
            return False

        client_ip = self._client_ip()
        direct_loopback = self._is_direct_loopback_request()
        user = self._require_auth(vault_id=mcp_vid, path=path)
        if user is None:
            return True
        auth_hdr = self.headers.get("Authorization") or ""  # type: ignore[attr-defined]

        if path in {"/v1/memory/recall", "/v1/memory/save"}:
            mem_engine = getattr(self.gateway, "memory_engine", None)
            if mem_engine is None:
                self._send_json(
                    501,
                    {
                        "code": "MEMORY_UNAVAILABLE",
                        "error": "Local memory engine is not enabled on this gateway",
                        "spoken_hint": "当前本地网关未启用记忆功能。",
                    },
                )
                return True
            need_scope = "memory:read" if path == "/v1/memory/recall" else "memory:write"
            if not self._require_scope(auth_hdr, need_scope, spoken_hint="当前令牌没有本地记忆权限。"):
                return True
            from .memory import is_incognito_active, is_project_private
            from .gateway_ask import sanitize_for_speech

            mem_root = getattr(mem_engine, "root_dir", None)
            if mem_root is None:
                mem_root = getattr(mem_engine, "memory_root", None)
            if is_incognito_active(memory_root=mem_root):
                self._send_json(
                    403,
                    {
                        "code": "INCOGNITO_ACTIVE",
                        "error": "Incognito privacy mode is active; local memory access paused",
                        "spoken_hint": "本地现在开启了隐私无痕模式，暂时不读写记忆。",
                    },
                )
                return True
            body, err = self._read_json_body()
            if err is not None or not isinstance(body, dict):
                self._send_json(400, {"error": err or "JSON object body required"})
                return True
            cfg_dir_for_privacy = mem_root.parent if isinstance(mem_root, Path) else None
            if path == "/v1/memory/recall":
                q = str(body.get("query") or "").strip()
                scope = str(body.get("scope") or "auto").strip().lower() or "auto"
                if scope not in {"auto", "global", "project"}:
                    scope = "auto"
                try:
                    limit = max(1, min(int(body.get("limit") or 5), 8))
                except (TypeError, ValueError):
                    limit = 5
                try:
                    hits = mem_engine.recall(
                        query=q,
                        scope=scope,
                        limit=limit * 2,
                        record_access=False,
                    )
                except (OSError, sqlite3.Error, ValueError) as exc:
                    self._send_json(500, {"error": f"Memory recall failed: {exc}"})
                    return True
                items_out: list[dict[str, Any]] = []
                speech_parts: list[str] = []
                for note, score in hits:
                    if (
                        note.scope == "project"
                        and note.project
                        and is_project_private(note.project, config_dir=cfg_dir_for_privacy)
                    ):
                        continue
                    clean_txt = apply_secret_scrub(str(note.text or ""))
                    spoken = sanitize_for_speech(clean_txt, max_chars=90)
                    if spoken and spoken not in speech_parts:
                        speech_parts.append(spoken)
                    items_out.append({
                        "id": note.note_id,
                        "kind": note.kind,
                        "scope": note.scope,
                        "text": clean_txt,
                        "score": round(float(score), 3),
                        "updated_at": str(getattr(note, "updated_at", "") or note.created_at or ""),
                    })
                    if len(items_out) >= limit:
                        break
                summary_speech = sanitize_for_speech("；".join(speech_parts[:3]), max_chars=170)
                if not summary_speech:
                    summary_speech = "本地记忆里暂时没找到相关的记录。"
                if self.gateway.telemetry is not None:
                    self.gateway.telemetry.record({
                        "client": "http",
                        "mode": "memory_recall",
                        "principal_uid": user.uid,
                        "vault_id": "__memory__",
                        "tool": "memory_recall",
                        "query": "",
                        "omit_query": True,
                        "elapsed_ms": 0.0,
                        "is_error": False,
                        "client_ip": client_ip,
                    })
                self._send_json(200, {
                    "items": items_out,
                    "count": len(items_out),
                    "summary_speech": summary_speech,
                })
                return True

            # POST /v1/memory/save
            raw_text = str(body.get("text") or "").strip()
            if not raw_text:
                self._send_json(400, {"error": "text is required"})
                return True
            raw_tags = body.get("tags")
            if raw_tags is not None and not isinstance(raw_tags, list):
                self._send_json(400, {"error": "tags must be a list of strings"})
                return True
            clean_save_text = apply_secret_scrub(raw_text)[:1200]
            kind = str(body.get("kind") or "fact").strip().lower() or "fact"
            if kind not in {"profile", "preference", "rule", "decision", "fact", "procedure", "episode", "pin"}:
                kind = "fact"
            tags = [str(t).strip()[:32] for t in (raw_tags or []) if str(t).strip()][:8]
            try:
                note, _save_meta = mem_engine.save(
                    clean_save_text,
                    kind=kind,
                    scope="global",
                    tags=tags,
                    author=user.uid,
                )
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return True
            except (OSError, sqlite3.Error) as exc:
                self._send_json(500, {"error": f"Memory save failed: {exc}"})
                return True
            if self.gateway.telemetry is not None:
                self.gateway.telemetry.record({
                    "client": "http",
                    "mode": "memory_save",
                    "principal_uid": user.uid,
                    "vault_id": "__memory__",
                    "tool": "memory_save",
                    "query": "",
                    "omit_query": True,
                    "elapsed_ms": 0.0,
                    "is_error": False,
                    "client_ip": client_ip,
                })
            self._send_json(200, {
                "ok": True,
                "id": note.note_id,
                "kind": note.kind,
                "speech": "好的，已经记在你的本地记忆里了。",
            })
            return True

        if path == "/v1/ask":
            if not self._require_scope(auth_hdr, "kb:ask", spoken_hint="当前令牌没有知识库问答权限。"):
                return True
            mgr = getattr(self.gateway, "ask_manager", None)
            if mgr is None:
                self._send_json(
                    501,
                    {
                        "code": "ASK_UNAVAILABLE",
                        "error": "Q&A engine is not enabled on this gateway",
                        "spoken_hint": "当前网关未启用知识库问答功能。",
                    },
                )
                return True
            body, err = self._read_json_body()
            if err is not None or not isinstance(body, dict):
                self._send_json(
                    400,
                    {"code": "INVALID_REQUEST", "error": err or "JSON object body required", "spoken_hint": "请求格式不正确。"},
                )
                return True
            tok_pol = self.gateway.tokens.get_token_llm_egress_policy(auth_hdr)
            has_remote = self.gateway.tokens.token_has_scope(auth_hdr, "kb:remote_proxy")
            status_code, started_obj = mgr.start_ask_job(
                principal=user,
                token_egress_policy=tok_pol,
                has_remote_scope=has_remote,
                body=body,
                client_ip=client_ip,
                is_direct_loopback=direct_loopback,
            )
            if status_code != 200:
                self._send_json(status_code, started_obj)
                return True

            job = started_obj
            lat_budget = body.get("latency_budget") if isinstance(body.get("latency_budget"), dict) else {}
            raw_deadline = lat_budget.get("sync_deadline_ms")
            try:
                sync_deadline_ms = (
                    max(10, min(60000, int(raw_deadline)))
                    if raw_deadline is not None and not isinstance(raw_deadline, bool)
                    else 6000
                )
            except (TypeError, ValueError):
                sync_deadline_ms = 6000
            allow_handoff = bool(lat_budget.get("allow_async_handoff", True))
            accept_hdr = (self.headers.get("Accept") or "").lower()  # type: ignore[attr-defined]
            want_sse = ("text/event-stream" in accept_hdr) or (body.get("stream") is True)
            deep_handoff = bool(job.effective_mode == "deep" and allow_handoff and 15000 > sync_deadline_ms)
            handoff_payload = {
                "job_id": job.job_id,
                "status": "running",
                "topic": job.topic,
                "poll_url": f"/v1/jobs/{job.job_id}",
                "stream_url": f"/v1/jobs/{job.job_id}/events",
                "spoken_hint": "这个问题需要仔细核对资料，我查好了再主动告诉你。",
            }

            if want_sse:
                try:
                    self._send_sse_headers()
                    cursor = 0
                    # Emit initial ack event (and any immediate events) before checking deep handoff
                    for seq_id, ev_name, payload in job.iter_events(
                        after_seq=0,
                        ping_interval=1.0,
                        deadline_at=job.created_at + (sync_deadline_ms / 1000.0),
                        check_closed=self._is_client_closed,
                    ):
                        if ev_name == "_deadline":
                            if allow_handoff:
                                self._write_sse_event(cursor, "handoff", {**handoff_payload, "last_seq": cursor})
                            else:
                                job.cancel(reason="timeout")
                                self._write_sse_event(
                                    cursor,
                                    "error",
                                    {
                                        "job_id": job.job_id,
                                        "code": "TIMEOUT",
                                        "error": "同步问答超时",
                                        "retryable": True,
                                        "spoken_hint": "等太久了，先不查了。",
                                    },
                                )
                            return True
                        if ev_name == "ping":
                            self._write_sse_event(0, "ping", None)
                            continue
                        cursor = max(cursor, seq_id)
                        self._write_sse_event(seq_id, ev_name, payload)
                        if ev_name == "ack" and deep_handoff:
                            self._write_sse_event(cursor, "handoff", {**handoff_payload, "last_seq": cursor})
                            return True
                        if ev_name in {"done", "error"}:
                            return True
                    if self._is_client_closed() and job.status == "running":
                        job.cancel(reason="client_disconnected")
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    self.close_connection = True
                    if job.status == "running":
                        job.cancel(reason="client_disconnected")
                return True

            # Non-streaming JSON mode
            if deep_handoff:
                self._send_json(202, handoff_payload)
                return True
            deadline_at = job.created_at + (sync_deadline_ms / 1000.0)
            with job._cond:
                while job.status == "running":
                    rem = deadline_at - time.monotonic()
                    if rem <= 0:
                        break
                    job._cond.wait(timeout=min(0.1, rem))
                cur_status = job.status
                cur_res = dict(job.result) if job.result is not None else None
                cur_err = dict(job.error) if job.error is not None else None
            if cur_status == "done" and cur_res is not None:
                self._send_json(200, cur_res)
                return True
            if cur_status in {"failed", "cancelled"} and cur_err is not None:
                http_err = 504 if cur_err.get("code") == "TIMEOUT" else (409 if cur_status == "cancelled" else 502)
                self._send_json(http_err, cur_err)
                return True
            if allow_handoff:
                self._send_json(202, handoff_payload)
            else:
                job.cancel(reason="timeout")
                self._send_json(
                    504,
                    {
                        "job_id": job.job_id,
                        "code": "TIMEOUT",
                        "error": "同步问答超时",
                        "retryable": True,
                        "spoken_hint": "等太久了，先不查了。",
                    },
                )
            return True

        if not self._require_scope(auth_hdr, "kb:context"):
            return True

        if is_mcp:
            req_vid = None if path == "/mcp" else path[len("/mcp/"):].strip("/")
            with self.gateway.checkout_service(req_vid) as (pinned_vid, pinned_svc):
                if pinned_svc is None:
                    self._send_json(404, {"error": f"Unknown vault in MCP route: {path}"})
                    return True
                if not user.can_access_vault(pinned_vid):
                    self._send_json(403, {"error": f"Access denied to vault '{pinned_vid}'"})
                    return True
                if not direct_loopback and self.gateway.is_service_private(pinned_vid, pinned_svc):
                    self._send_json(
                        403,
                        {
                            "code": "PRIVATE_LOCAL_ONLY",
                            "error": f"Vault '{pinned_vid}' is restricted to direct loopback access",
                        },
                    )
                    return True
                body, err = self._read_json_body()
                if err is not None:
                    status = 413 if "exceeds" in err else 400
                    self._send_json(status, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": err}})
                    return True
                if isinstance(body, list):
                    responses = []
                    for item in body:
                        r = handle_jsonrpc_message(pinned_svc, item, principal=user, slim_remote=True, client_ip=client_ip)
                        if r is not None:
                            responses.append(r)
                    if not responses:
                        self._send_empty(202)
                    else:
                        self._send_json(200, responses)
                    return True
                if isinstance(body, dict):
                    resp = handle_jsonrpc_message(pinned_svc, body, principal=user, slim_remote=True, client_ip=client_ip)
                    if resp is None:
                        self._send_empty(202)
                    else:
                        self._send_json(200, resp)
                    return True
                self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
                return True

        # /v1/context, /v1/read, /v1/search, /v1/list, or /v1/visual
        body, err = self._read_json_body()
        if err is not None or not isinstance(body, dict):
            self._send_json(400, {"error": err or "JSON object body required"})
            return True
        body = dict(body)
        body.pop("user", None)
        body.pop("groups", None)
        tok_pol = self.gateway.tokens.get_token_llm_egress_policy(auth_hdr)
        has_remote = self.gateway.tokens.token_has_scope(auth_hdr, "kb:remote_proxy")
        mgr = getattr(self.gateway, "ask_manager", None)

        if path == "/v1/context" and "vaults" in body and mgr is not None:
            t_call0 = time.perf_counter()
            status, out = mgr.multi_vault_context(
                body.get("vaults"),
                body,
                principal=user,
                has_remote_scope=has_remote,
                token_egress_policy=tok_pol,
                is_direct_loopback=direct_loopback,
            )
            if self.gateway.telemetry is not None:
                omit_q = (
                    bool(body.get("omit_query"))
                    or bool(out.get("sensitive"))
                    or bool(out.get("force_omit_query"))
                    or (str(out.get("llm_egress") or "") in RESTRICTED_EGRESS)
                    or (tok_pol in RESTRICTED_EGRESS)
                    or (status == 403)
                )
                err_code_out = str(out.get("code") or status)
                self.gateway.telemetry.record({
                    "client": "http",
                    "mode": "http_multi",
                    "principal_uid": user.uid,
                    "vault_id": ",".join(out.get("vaults") or []) if isinstance(out.get("vaults"), list) else "multi",
                    "tool": "wiki_context",
                    "query": "" if omit_q else str(body.get("question") or ""),
                    "omit_query": omit_q,
                    "elapsed_ms": float(out.get("elapsed_ms") or round((time.perf_counter() - t_call0) * 1000.0, 2)),
                    "wiki_count": int(out.get("wiki_count") or 0),
                    "primary_count": int(out.get("primary_count") or 0),
                    "memory_count": int(out.get("memory_count") or 0),
                    "acl_filtered_count": int(out.get("acl_filtered_count") or 0),
                    "hit_sources": [],
                    "is_error": status >= 400,
                    "error_text": (
                        (f"REDACTED:{err_code_out}" if omit_q else str(out.get("error") or "")[:300])
                        if status >= 400
                        else ""
                    ),
                    "client_ip": client_ip,
                })
            self._send_json(status, out)
            return True

        req_vid = str(body.pop("vault", "") or "").strip() or None
        with self.gateway.checkout_service(req_vid) as (vid, svc):
            return self._handle_v1_vault_request(
                path=path,
                body=body,
                req_vid=req_vid,
                vid=vid,
                svc=svc,
                user=user,
                tok_pol=tok_pol,
                has_remote=has_remote,
                mgr=mgr,
                direct_loopback=direct_loopback,
                client_ip=client_ip,
            )

    def _handle_v1_vault_request(
        self,
        *,
        path: str,
        body: dict[str, Any],
        req_vid: str | None,
        vid: str,
        svc: KBService | None,
        user: Principal,
        tok_pol: str,
        has_remote: bool,
        mgr: Any,
        direct_loopback: bool,
        client_ip: str,
    ) -> bool:
        if svc is None and path == "/v1/context" and req_vid and mgr is not None:
            t_call0 = time.perf_counter()
            status, out = mgr.proxy_remote_context(
                req_vid,
                body,
                principal=user,
                has_remote_scope=has_remote,
                token_egress_policy=tok_pol,
                is_direct_loopback=direct_loopback,
            )
            if status != 404 and self.gateway.telemetry is not None:
                omit_q = (
                    bool(body.get("omit_query"))
                    or bool(out.get("sensitive"))
                    or bool(out.get("force_omit_query"))
                    or (str(out.get("llm_egress") or "") in RESTRICTED_EGRESS)
                    or (tok_pol in RESTRICTED_EGRESS)
                    or (status == 403)
                )
                err_code_out = str(out.get("code") or status)
                self.gateway.telemetry.record({
                    "client": "http",
                    "mode": "http_remote_proxy",
                    "principal_uid": user.uid,
                    "vault_id": req_vid,
                    "tool": "wiki_context",
                    "query": "" if omit_q else str(body.get("question") or ""),
                    "omit_query": omit_q,
                    "elapsed_ms": float(out.get("elapsed_ms") or round((time.perf_counter() - t_call0) * 1000.0, 2)),
                    "wiki_count": int(out.get("wiki_count") or 0),
                    "primary_count": int(out.get("primary_count") or 0),
                    "memory_count": int(out.get("memory_count") or 0),
                    "acl_filtered_count": int(out.get("acl_filtered_count") or 0),
                    "hit_sources": [],
                    "is_error": status >= 400,
                    "error_text": (
                        (f"REDACTED:{err_code_out}" if omit_q else str(out.get("error") or "")[:300])
                        if status >= 400
                        else ""
                    ),
                    "client_ip": client_ip,
                })
            self._send_json(status, out)
            return True
        if svc is None:
            self._send_json(404, {"error": f"Unknown vault '{req_vid}'"})
            return True
        if not user.can_access_vault(vid):
            self._send_json(403, {"error": f"Access denied to vault '{vid}'"})
            return True
        is_sens = self.gateway.is_service_private(vid, svc)
        if is_sens and not direct_loopback:
            if self.gateway.telemetry is not None:
                self.gateway.telemetry.record({
                    "client": "http",
                    "mode": "http",
                    "principal_uid": user.uid,
                    "vault_id": vid or "",
                    "tool": path.rsplit("/", 1)[-1],
                    "query": "",
                    "omit_query": True,
                    "elapsed_ms": 0.0,
                    "is_error": True,
                    "error_text": "REDACTED:PRIVATE_LOCAL_ONLY",
                    "client_ip": client_ip,
                })
            self._send_json(
                403,
                {
                    "code": "PRIVATE_LOCAL_ONLY",
                    "error": f"Vault '{vid}' is restricted to direct loopback access",
                },
            )
            return True
        try:
            live_cfg = self.gateway.get_effective_vault_config(vid, svc)
        except Exception:
            self._send_json(
                403,
                {
                    "code": "PRIVATE_LOCAL_ONLY",
                    "error": f"Vault '{vid}' configuration unreadable; failing closed",
                },
            )
            return True
        v_egress = resolve_vault_llm_egress(live_cfg.llm_egress, vault_sensitive=is_sens)
        eff_egress = resolve_effective_llm_egress(
            tok_pol,
            vault_sensitive=is_sens,
            vault_llm_egress=live_cfg.llm_egress,
        )
        req_omit_q = (
            bool(body.get("omit_query"))
            or is_sens
            or (eff_egress in RESTRICTED_EGRESS)
            or (tok_pol in RESTRICTED_EGRESS)
        )
        t_call0 = time.perf_counter()

        if path == "/v1/visual":
            sem = getattr(self.gateway, "_visual_sem", None)
            if sem is not None and not sem.acquire(blocking=False):
                self._send_json(429, {"code": "VISUAL_BUSY", "error": "Visual inspection concurrency limit reached"})
                return True
            cancel_ev = threading.Event()
            done_ev = threading.Event()

            def _watch_disconnect() -> None:
                while not done_ev.wait(0.1):
                    if self._is_client_closed():
                        cancel_ev.set()
                        return

            watcher = threading.Thread(target=_watch_disconnect, daemon=True)
            watcher.start()
            try:
                res, is_err = svc.tool_inspect_visual(body, principal=user, cancel_event=cancel_ev)
            finally:
                done_ev.set()
                watcher.join(timeout=0.5)
                if sem is not None:
                    sem.release()
            call_elapsed_ms = round((time.perf_counter() - t_call0) * 1000.0, 2)
            out_dict = res if isinstance(res, dict) else {"content": res}
            if is_err:
                status = 499 if out_dict.get("code") == "CANCELLED" else (
                    403 if "Access denied" in str(out_dict.get("error") or "") else 400
                )
                svc._record_telemetry(
                    principal=user,
                    tool="wiki_inspect_visual",
                    args=body,
                    out=out_dict,
                    elapsed_ms=call_elapsed_ms,
                    is_err=True,
                    is_remote=True,
                    client_ip=client_ip,
                    force_omit_query=req_omit_q,
                )
                self._send_json(status, out_dict)
                return True
            svc._record_telemetry(
                principal=user,
                tool="wiki_inspect_visual",
                args=body,
                out={},
                elapsed_ms=call_elapsed_ms,
                is_err=False,
                is_remote=True,
                client_ip=client_ip,
                force_omit_query=req_omit_q,
            )
            accept_hdr = str(self.headers.get("Accept") or "").lower()  # type: ignore[attr-defined]
            prefer_json = "application/json" in accept_hdr and "image/" not in accept_hdr
            blocks = res if isinstance(res, list) else []
            img_blk = next((b for b in blocks if isinstance(b, dict) and b.get("type") == "image" and b.get("data")), None)
            txt_blk = next((b for b in blocks if isinstance(b, dict) and b.get("type") == "text" and b.get("text")), None)
            if img_blk is not None and not prefer_json:
                try:
                    img_bytes = base64.b64decode(str(img_blk["data"]), validate=False)
                except Exception:
                    img_bytes = b""
                meta_obj: Any = {}
                if txt_blk is not None:
                    try:
                        meta_obj = json.loads(str(txt_blk["text"]))
                    except ValueError:
                        meta_obj = {"text": str(txt_blk["text"])}
                meta_hdr_bytes = json.dumps(meta_obj, ensure_ascii=True, separators=(",", ":")).encode("ascii")
                if img_bytes and len(img_bytes) <= MAX_VISUAL_IMAGE_BYTES and len(meta_hdr_bytes) <= MAX_VISUAL_META_HEADER_BYTES:
                    mime = str(img_blk.get("mimeType") or "image/png")
                    self._send_bytes(
                        200,
                        img_bytes,
                        content_type=mime,
                        extra_headers={"X-WCTX-Visual-Meta": meta_hdr_bytes.decode("ascii")},
                    )
                    return True
            json_raw = json.dumps({"content": blocks}, ensure_ascii=False).encode("utf-8")
            if len(json_raw) > MAX_VISUAL_JSON_BYTES:
                self._send_json(413, {"code": "VISUAL_TOO_LARGE", "error": "Visual payload exceeds 6MB JSON limit"})
                return True
            self._send_bytes(200, json_raw, content_type="application/json; charset=utf-8")
            return True

        if path == "/v1/context":
            errata_only = bool(body.get("errata_only"))
            out = svc.tool_context(body, principal=user, errata_only=errata_only, vault_id=vid or "")
            if isinstance(out, dict):
                if isinstance(out.get("context_markdown"), str):
                    out["context_markdown"] = apply_secret_scrub(out["context_markdown"])
                out.setdefault("vault_llm_egress", v_egress)
                out.setdefault("llm_egress", eff_egress)
                out.setdefault("force_omit_query", req_omit_q)
            tool_name = "wiki_context"
        elif path == "/v1/search":
            out = svc.tool_search(body, principal=user)
            tool_name = "wiki_search"
        elif path == "/v1/list":
            out = svc.tool_list(body, principal=user)
            tool_name = "wiki_list"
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
            force_omit_query=req_omit_q or (status == 403),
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
