"""AI Client MCP Configuration Manager for 19+ mainstream AI Agents, IDEs, CLIs, and Desktop Apps.

Supports:
- Auto-detecting installed AI clients (IDE editors, coding CLIs, and desktop assistants) and
  parsing currently configured `wiki-context` MCP servers plus preserving non-wctx MCP count;
- Lossless, atomic configuration syncing and disconnecting (preserving unrelated MCP servers,
  comments, and settings across JSON/JSONC, TOML, and YAML formats);
- Generating ready-to-copy snippets for both Local Stdio (`wctx serve`) and Token-Authenticated
  Gateway (`streamable-http` / `wctx bridge`) modes.
"""

from __future__ import annotations

import getpass
import json
import os
import re
import shlex
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .state_lock import atomic_write_text


def _platform_app_support_dir(h: Path, *, allow_env: bool) -> Path:
    """Return platform Application Support / Roaming / XDG config root under `h`."""
    if os.name == "nt":
        if allow_env:
            appdata = (os.environ.get("APPDATA") or "").strip()
            if appdata:
                return Path(appdata).expanduser()
        return h / "AppData" / "Roaming"
    if sys.platform == "darwin":
        return h / "Library" / "Application Support"
    if allow_env:
        xdg = (os.environ.get("XDG_CONFIG_HOME") or "").strip()
        if xdg:
            return Path(xdg).expanduser()
    return h / ".config"


def hermes_home_dir(home: Path | None = None) -> Path:
    """Resolve the Hermes Agent home directory (`~/.hermes` on POSIX, `%LOCALAPPDATA%\\hermes` on Windows)."""
    h = (home or Path.home()).expanduser().resolve()
    if home is None:
        env_home = (os.environ.get("HERMES_HOME") or "").strip()
        if env_home:
            return Path(env_home).expanduser().resolve()
    if os.name == "nt":
        local_base = (
            Path(os.environ["LOCALAPPDATA"]).expanduser()
            if home is None and (os.environ.get("LOCALAPPDATA") or "").strip()
            else h / "AppData" / "Local"
        )
        win_dir = local_base / "hermes"
        if not win_dir.is_dir() and (h / ".hermes").is_dir():
            return h / ".hermes"
        return win_dir
    return h / ".hermes"


def _dir_has_real_footprint(path: Path) -> bool:
    """Return True if `path` exists and has non-skills user data/config entries."""
    try:
        if not path.is_dir():
            return False
        for child in path.iterdir():
            if child.name not in {"skills", ".DS_Store"}:
                return True
        return False
    except OSError:
        return False


def _macos_app_exists(app_names: tuple[str, ...]) -> bool:
    """Check `/Applications` and `~/Applications` for installed macOS `.app` bundles."""
    if sys.platform != "darwin" or not app_names:
        return False
    roots = (Path("/Applications"), Path.home() / "Applications")
    for app_name in app_names:
        for root in roots:
            if (root / app_name).exists():
                return True
    return False


def _strip_json_comments(raw: str) -> str:
    """Strip `//` line comments and `/* ... */` block comments outside double-quoted strings."""
    out: list[str] = []
    i = 0
    n = len(raw)
    in_string = False
    escaped = False
    while i < n:
        ch = raw[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == "/":
                i += 2
                while i < n and raw[i] != "\n":
                    i += 1
                continue
            if nxt == "*":
                i += 2
                while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                    i += 1
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_trailing_json_commas(raw: str) -> str:
    """Remove trailing commas before `}` or `]` outside double-quoted strings."""
    out: list[str] = []
    i = 0
    n = len(raw)
    in_string = False
    escaped = False
    while i < n:
        ch = raw[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and raw[j] in " \t\r\n":
                j += 1
            if j < n and raw[j] in "}]":
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _load_json_lenient(raw: str) -> Any:
    """Parse JSON cleanly, falling back to JSONC (comments + trailing commas) when needed."""
    try:
        return json.loads(raw)
    except ValueError:
        cleaned = _strip_trailing_json_commas(_strip_json_comments(raw))
        return json.loads(cleaned)


@dataclass(frozen=True)
class ClientSpec:
    id: str
    name: str
    vendor: str
    category: str  # "ide" | "cli" | "desktop"
    format: str
    description: str
    app_bundles: tuple[str, ...] = ()
    cli_binaries: tuple[str, ...] = ()

    def config_path(self, home: Path | None = None) -> Path:
        h = (home or Path.home()).expanduser().resolve()
        app_sup = _platform_app_support_dir(h, allow_env=(home is None))
        if self.id == "dsh":
            desktop = h / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml"
            web = h / ".dsh" / "profiles" / "web" / "cordis.patch.yml"
            if not desktop.is_file() and web.is_file():
                return web
            return desktop
        if self.id == "hermes":
            return hermes_home_dir(home) / "config.yaml"
        if self.id == "codex":
            return h / ".codex" / "config.toml"
        if self.id == "claude":
            return h / ".claude.json"
        if self.id == "workbuddy":
            return h / ".workbuddy" / "mcp.json"
        if self.id == "cursor":
            return h / ".cursor" / "mcp.json"
        if self.id == "agy":
            return h / ".gemini" / "config" / "mcp_config.json"
        if self.id == "claude-desktop":
            return app_sup / "Claude" / "claude_desktop_config.json"
        if self.id == "vscode":
            return app_sup / "Code" / "User" / "mcp.json"
        if self.id == "windsurf":
            return h / ".codeium" / "windsurf" / "mcp_config.json"
        if self.id == "trae":
            cn_cfg = h / ".trae-cn" / "mcp.json"
            intl_cfg = h / ".trae" / "mcp.json"
            if cn_cfg.is_file():
                return cn_cfg
            if intl_cfg.is_file():
                return intl_cfg
            if (app_sup / "Trae CN").is_dir() or (home is None and _macos_app_exists(("Trae CN.app",))):
                return cn_cfg
            return intl_cfg
        if self.id == "kiro":
            return h / ".kiro" / "settings" / "mcp.json"
        if self.id == "cline":
            vsc_dir = app_sup / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev"
            if vsc_dir.is_dir():
                return vsc_dir / "settings" / "cline_mcp_settings.json"
            if _dir_has_real_footprint(h / ".cline"):
                return h / ".cline" / "data" / "settings" / "cline_mcp_settings.json"
            return vsc_dir / "settings" / "cline_mcp_settings.json"
        if self.id == "roo-code":
            roo_settings = app_sup / "Code" / "User" / "globalStorage" / "rooveterinaryinc.roo-cline" / "settings"
            legacy_file = roo_settings / "cline_mcp_settings.json"
            modern_file = roo_settings / "mcp_settings.json"
            if not modern_file.is_file() and legacy_file.is_file():
                return legacy_file
            return modern_file
        if self.id == "qwen-code":
            return h / ".qwen" / "settings.json"
        if self.id == "kimi":
            kimi_code = h / ".kimi-code" / "mcp.json"
            kimi_legacy = h / ".kimi" / "mcp.json"
            if kimi_code.is_file() or (not kimi_legacy.is_file() and _dir_has_real_footprint(h / ".kimi-code")):
                return kimi_code
            if kimi_legacy.is_file() or _dir_has_real_footprint(h / ".kimi"):
                return kimi_legacy
            return kimi_code
        if self.id == "opencode":
            return h / ".config" / "opencode" / "opencode.json"
        if self.id == "zed":
            if os.name == "nt":
                return app_sup / "Zed" / "settings.json"
            return h / ".config" / "zed" / "settings.json"
        if self.id == "lmstudio":
            return h / ".lmstudio" / "mcp.json"
        raise ValueError(f"Unknown client id: {self.id}")

    def _home_dir_detected(self, home: Path | None = None) -> bool:
        h = (home or Path.home()).expanduser().resolve()
        app_sup = _platform_app_support_dir(h, allow_env=(home is None))
        if self.id == "dsh":
            return (h / ".dsh").is_dir()
        if self.id == "hermes":
            hh = hermes_home_dir(home)
            return (hh / "config.yaml").is_file() or _dir_has_real_footprint(hh)
        if self.id == "codex":
            return (h / ".codex").is_dir()
        if self.id == "claude":
            return (h / ".claude").is_dir() or (h / ".claude.json").is_file()
        if self.id == "workbuddy":
            return (h / ".workbuddy").is_dir()
        if self.id == "cursor":
            return (h / ".cursor").is_dir()
        if self.id == "agy":
            return (
                (h / ".gemini" / "config").is_dir()
                or (h / ".gemini" / "antigravity").is_dir()
                or (app_sup / "com.google.GeminiMacOS").is_dir()
            )
        if self.id == "claude-desktop":
            return _dir_has_real_footprint(app_sup / "Claude")
        if self.id == "vscode":
            return _dir_has_real_footprint(app_sup / "Code" / "User")
        if self.id == "windsurf":
            return _dir_has_real_footprint(h / ".codeium" / "windsurf") or _dir_has_real_footprint(app_sup / "Windsurf" / "User")
        if self.id == "trae":
            return (
                _dir_has_real_footprint(h / ".trae")
                or _dir_has_real_footprint(h / ".trae-cn")
                or _dir_has_real_footprint(app_sup / "Trae" / "User")
                or _dir_has_real_footprint(app_sup / "Trae CN" / "User")
            )
        if self.id == "kiro":
            return (h / ".kiro" / "settings").is_dir() or _dir_has_real_footprint(h / ".kiro")
        if self.id == "cline":
            return (
                (app_sup / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev").is_dir()
                or _dir_has_real_footprint(h / ".cline")
            )
        if self.id == "roo-code":
            # Avoid false positives from skills-only `~/.roo/skills`.
            return (
                (app_sup / "Code" / "User" / "globalStorage" / "rooveterinaryinc.roo-cline").is_dir()
                or (h / ".roo" / "mcp.json").is_file()
            )
        if self.id == "qwen-code":
            return _dir_has_real_footprint(h / ".qwen")
        if self.id == "kimi":
            return _dir_has_real_footprint(h / ".kimi-code") or _dir_has_real_footprint(h / ".kimi")
        if self.id == "opencode":
            return _dir_has_real_footprint(h / ".config" / "opencode")
        if self.id == "zed":
            return _dir_has_real_footprint(self.config_path(home).parent)
        if self.id == "lmstudio":
            return _dir_has_real_footprint(h / ".lmstudio")
        return False

    def detect_installation(self, home: Path | None = None) -> tuple[bool, list[str]]:
        """Return `(installed, detected_via)` without peeking host system apps when `home` is sandboxed."""
        signals: list[str] = []
        cpath = self.config_path(home)
        if cpath.is_file():
            signals.append("config_file")
        if self._home_dir_detected(home):
            signals.append("client_dir")
        if home is None:
            if self.app_bundles and _macos_app_exists(self.app_bundles):
                signals.append("app_bundle")
            if self.cli_binaries and any(shutil.which(b) for b in self.cli_binaries):
                signals.append("cli_binary")
        return (len(signals) > 0), signals

    def client_dir_exists(self, home: Path | None = None) -> bool:
        return self._home_dir_detected(home)


CLIENT_SPECS: tuple[ClientSpec, ...] = (
    ClientSpec(
        id="claude",
        name="Claude Code",
        vendor="Anthropic",
        category="cli",
        format="claude-json",
        description="无损合并写入 ~/.claude.json 的顶层 mcpServers 字段",
        cli_binaries=("claude",),
    ),
    ClientSpec(
        id="cursor",
        name="Cursor",
        vendor="Anysphere",
        category="ide",
        format="cursor-json",
        description="无损合并写入 ~/.cursor/mcp.json 的 mcpServers 字段",
        app_bundles=("Cursor.app",),
        cli_binaries=("cursor",),
    ),
    ClientSpec(
        id="codex",
        name="Codex CLI",
        vendor="OpenAI",
        category="cli",
        format="codex-toml",
        description="写入 ~/.codex/config.toml 的 [mcp_servers.<id>] 段落",
        cli_binaries=("codex",),
    ),
    ClientSpec(
        id="agy",
        name="Antigravity / Gemini",
        vendor="Google",
        category="ide",
        format="agy-json",
        description="无损合并写入 ~/.gemini/config/mcp_config.json 的 mcpServers 字段（Antigravity 与 Gemini 桌面端共用）",
        app_bundles=("Antigravity.app", "Antigravity IDE.app", "Gemini.app"),
    ),
    ClientSpec(
        id="workbuddy",
        name="WorkBuddy",
        vendor="Tencent",
        category="desktop",
        format="workbuddy-json",
        description="写入 ~/.workbuddy/mcp.json（兼容 stdio 与 streamable-http）",
        app_bundles=("WorkBuddy.app",),
    ),
    ClientSpec(
        id="dsh",
        name="DeepSeek Harness (DSH)",
        vendor="DeepSeek",
        category="desktop",
        format="dsh-yaml",
        description="写入 ~/.dsh/profiles/desktop/cordis.patch.yml 并递增版本号触发热重载",
    ),
    ClientSpec(
        id="hermes",
        name="Hermes Agent",
        vendor="Nous Research",
        category="cli",
        format="hermes-yaml",
        description="无损合并写入 ~/.hermes/config.yaml 的 mcp_servers 字段",
        cli_binaries=("hermes",),
    ),
    ClientSpec(
        id="claude-desktop",
        name="Claude Desktop",
        vendor="Anthropic",
        category="desktop",
        format="standard-json",
        description="无损合并写入 Claude Desktop claude_desktop_config.json 的 mcpServers 字段",
        app_bundles=("Claude.app",),
    ),
    ClientSpec(
        id="vscode",
        name="VS Code (Copilot)",
        vendor="Microsoft",
        category="ide",
        format="vscode-json",
        description="无损合并写入 VS Code 用户 mcp.json 的 servers 字段",
        app_bundles=("Visual Studio Code.app",),
        cli_binaries=("code",),
    ),
    ClientSpec(
        id="windsurf",
        name="Windsurf",
        vendor="Codeium",
        category="ide",
        format="windsurf-json",
        description="无损合并写入 ~/.codeium/windsurf/mcp_config.json 的 mcpServers 字段",
        app_bundles=("Windsurf.app",),
        cli_binaries=("windsurf",),
    ),
    ClientSpec(
        id="trae",
        name="Trae",
        vendor="ByteDance",
        category="ide",
        format="http-json",
        description="无损合并写入 Trae 全局 mcp.json 的 mcpServers 字段",
        app_bundles=("Trae.app", "Trae CN.app"),
    ),
    ClientSpec(
        id="kiro",
        name="Kiro",
        vendor="AWS",
        category="ide",
        format="http-json",
        description="无损合并写入 ~/.kiro/settings/mcp.json 的 mcpServers 字段",
        app_bundles=("Kiro.app",),
        cli_binaries=("kiro-cli", "kiro"),
    ),
    ClientSpec(
        id="cline",
        name="Cline",
        vendor="Cline",
        category="ide",
        format="http-json",
        description="无损合并写入 Cline 插件的 cline_mcp_settings.json 配置文件",
        cli_binaries=("cline",),
    ),
    ClientSpec(
        id="roo-code",
        name="Roo Code",
        vendor="Roo",
        category="ide",
        format="http-json",
        description="无损合并写入 Roo Code 插件的 mcp_settings.json 配置文件",
    ),
    ClientSpec(
        id="qwen-code",
        name="Qwen Code",
        vendor="Alibaba",
        category="cli",
        format="gemini-json",
        description="无损合并写入 ~/.qwen/settings.json 的 mcpServers 字段",
        cli_binaries=("qwen",),
    ),
    ClientSpec(
        id="kimi",
        name="Kimi CLI",
        vendor="Moonshot",
        category="cli",
        format="http-json",
        description="无损合并写入 ~/.kimi-code/mcp.json 的 mcpServers 字段",
        cli_binaries=("kimi",),
    ),
    ClientSpec(
        id="opencode",
        name="OpenCode",
        vendor="SST",
        category="cli",
        format="opencode-json",
        description="无损合并写入 ~/.config/opencode/opencode.json 的 mcp 字段",
        cli_binaries=("opencode",),
    ),
    ClientSpec(
        id="zed",
        name="Zed",
        vendor="Zed Industries",
        category="ide",
        format="zed-json",
        description="无损合并写入 Zed settings.json 的 context_servers 字段",
        app_bundles=("Zed.app",),
        cli_binaries=("zed",),
    ),
    ClientSpec(
        id="lmstudio",
        name="LM Studio",
        vendor="LM Studio",
        category="desktop",
        format="http-json",
        description="无损合并写入 ~/.lmstudio/mcp.json 的 mcpServers 字段",
        app_bundles=("LM Studio.app",),
    ),
)

CLIENT_BY_ID: dict[str, ClientSpec] = {c.id: c for c in CLIENT_SPECS}


def default_shim_path() -> Path:
    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return local_app / "Programs" / "WikiContext" / "bin" / "wctx.cmd"
    return Path.home() / ".local" / "bin" / "wctx"


def _is_relocatable_app_bundle_path(p: str) -> bool:
    norm = p.replace("\\", "/")
    return ".app/Contents/" in norm or "/AppData/Local/Temp/_MEI" in norm


def _unwrap_posix_wctx_shim(path: Path) -> str | None:
    """Resolve `#!/bin/sh\\nexec '/path/to/wctx' "$@"` wrapper shims to the direct executable."""
    if os.name == "nt":
        return None
    try:
        if not path.is_file() or path.stat().st_size > 4096:
            return None
        with path.open("rb") as fh:
            head = fh.read(512)
        if not head.startswith(b"#!/bin/sh"):
            return None
        text = head.decode("utf-8", errors="ignore")
    except OSError:
        return None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            tokens = shlex.split(line)
        except ValueError:
            continue
        if len(tokens) >= 2 and tokens[0] == "exec":
            target = Path(tokens[1]).expanduser()
            if target.is_file() and os.access(target, os.X_OK):
                return str(target.resolve())
            return None
    return None


_MACOS_SANDBOX_EXEC_PREFIXES: tuple[str, ...] = (
    "/opt/",
    "/usr/",
    "/Library/",
    "/System/",
    "/bin/",
    "/sbin/",
)
_MACOS_SANDBOX_WCTX_CANDIDATES: tuple[str, ...] = (
    "/opt/homebrew/bin/wctx",
    "/usr/local/bin/wctx",
)


def _is_macos_sandbox_exec_path(path: Path) -> bool:
    """Return True if `path` (and its shebang/shim target) stays within macOS Gemini sandbox exec prefixes."""
    if os.name == "nt":
        return False
    try:
        if not path.is_file() or not os.access(path, os.X_OK):
            return False
        resolved = str(path.resolve())
    except OSError:
        return False
    if not resolved.startswith(_MACOS_SANDBOX_EXEC_PREFIXES):
        return False

    unwrapped = _unwrap_posix_wctx_shim(path)
    if unwrapped is not None:
        return str(Path(unwrapped).resolve()).startswith(_MACOS_SANDBOX_EXEC_PREFIXES)

    try:
        with path.open("rb") as fh:
            first_line = fh.read(256).splitlines()[0]
    except (OSError, IndexError):
        return True

    if first_line.startswith(b"#!"):
        shebang = first_line[2:].decode("utf-8", errors="ignore").strip()
        try:
            tokens = shlex.split(shebang)
        except ValueError:
            tokens = shebang.split()
        if tokens:
            interp_tok = tokens[0]
            if Path(interp_tok).name == "env" and len(tokens) >= 2:
                interp_tok = tokens[1]
            interp_path = shutil.which(interp_tok) if "/" not in interp_tok else interp_tok
            if not interp_path:
                return False
            try:
                if not str(Path(interp_path).resolve()).startswith(_MACOS_SANDBOX_EXEC_PREFIXES):
                    return False
            except OSError:
                return False
    return True


def resolve_wctx_command(*, sandbox_safe: bool = False) -> tuple[str, list[str]]:
    """Return `(command, base_args)` to invoke `wctx` reliably across environments."""
    shim_env = (os.environ.get("WCTX_SHIM_PATH") or "").strip()
    shim_default = str(default_shim_path())

    if sandbox_safe and sys.platform == "darwin":
        sandbox_candidates: list[str | None] = [
            shim_env or None,
            *_MACOS_SANDBOX_WCTX_CANDIDATES,
            shutil.which("wctx"),
        ]
        for cand in sandbox_candidates:
            if not cand:
                continue
            p = Path(cand)
            if _is_macos_sandbox_exec_path(p):
                if str(p).startswith(_MACOS_SANDBOX_EXEC_PREFIXES):
                    return str(p), []
                return str(p.resolve()), []

    candidates: list[str | None] = [
        shim_env or None,
        shim_default,
        sys.executable if getattr(sys, "frozen", False) else None,
        shutil.which("wctx"),
        "/opt/homebrew/bin/wctx",
        "/usr/local/bin/wctx",
        str(Path.home() / ".local" / "bin" / "wctx"),
    ]
    for candidate in candidates:
        if not candidate:
            continue
        p = Path(candidate)
        if p.is_file() and (os.name == "nt" or os.access(p, os.X_OK)):
            resolved = str(p.resolve())
            if _is_relocatable_app_bundle_path(resolved) and Path(shim_default).is_file():
                return shim_default, []
            return resolved, []
    return sys.executable, ["-m", "wiki_context"]


def default_kb_user() -> str:
    return (os.environ.get("WCTX_USER") or os.environ.get("KB_USER") or os.environ.get("USER") or getpass.getuser() or "local").strip()


def explicit_kb_user() -> str:
    """Return an explicitly configured user identity without OS USER / getpass fallback."""
    for key in ("WCTX_USER", "WIKI_USER", "KB_USER"):
        cand = str(os.environ.get(key) or "").strip()
        if cand and cand.lower() not in {"local", "anonymous"}:
            return cand
    return ""


def _is_wctx_entry(
    command: str,
    args: list[str],
    url: str = "",
    headers: dict[str, Any] | None = None,
) -> bool:
    cmd_low = (command or "").lower()
    joined_args = " ".join(str(a) for a in (args or ())).lower()
    if _is_hub_serve_args(args) or _is_memory_serve_args(args) or _is_dingtalk_serve_args(args):
        return True
    if any(k in cmd_low for k in ("wctx", "wiki-context", "wiki_context")):
        return True
    if any(k in joined_args for k in ("kb_mcp.py", "wiki_context", "wctx", "remote_stdio.py")):
        return True
    if isinstance(headers, dict):
        auth = str(headers.get("Authorization") or headers.get("authorization") or "")
        if "wctx_" in auth or headers.get("X-WCTX-Client"):
            return True
    if url and "/mcp" in url and ("8765" in url or "8090" in url or "8421" in url or "wctx" in url):
        return True
    return False


def _extract_vault_from_args(args: list[str]) -> str:
    for i, a in enumerate(args):
        if a == "--vault" and i + 1 < len(args):
            return str(args[i + 1])
        if a.startswith("--vault="):
            return a.split("=", 1)[1]
    return ""


def _is_memory_serve_args(args: list[str]) -> bool:
    for i in range(len(args) - 1):
        if args[i] == "memory" and args[i + 1] == "serve":
            return True
    return False


def _is_hub_serve_args(args: list[str]) -> bool:
    for i in range(len(args) - 1):
        if args[i] == "hub" and args[i + 1] == "serve":
            return True
    return False


def _is_dingtalk_serve_args(args: list[str]) -> bool:
    for i in range(len(args) - 1):
        if args[i] == "dingtalk" and args[i + 1] == "serve":
            return True
    return False


def _format_stdio_mode_args(base_args: list[str], server_spec: dict[str, Any]) -> list[str]:
    mode = str(server_spec.get("mode") or "").strip().lower()
    if mode not in {"hub", "memory", "dingtalk"}:
        raise ValueError(f"Unsupported stdio mode: {mode}")
    out = [*base_args, mode, "serve"]
    cfg_dir = str(server_spec.get("config_dir") or "").strip()
    if cfg_dir:
        out.extend(["--config-dir", cfg_dir])
    if mode == "dingtalk":
        dws_home = str(server_spec.get("dws_home") or "").strip()
        if dws_home:
            out.extend(["--dws-home", str(Path(dws_home).expanduser().resolve())])
    return out


def _extract_config_dir_from_args(args: list[str]) -> str:
    for i, a in enumerate(args):
        if a == "--config-dir" and i + 1 < len(args):
            return str(args[i + 1])
        if a.startswith("--config-dir="):
            return a.split("=", 1)[1]
    return ""


def _extract_dws_home_from_args(args: list[str]) -> str:
    for i, a in enumerate(args):
        if a == "--dws-home" and i + 1 < len(args):
            return str(args[i + 1])
        if a.startswith("--dws-home="):
            return a.split("=", 1)[1]
    return ""


def _extract_url_from_args(args: list[str]) -> str:
    for i, a in enumerate(args):
        if a == "--url" and i + 1 < len(args):
            return str(args[i + 1])
        if a.startswith("--url="):
            return a.split("=", 1)[1]
    return ""


def _atomic_write_with_backup(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        bak = path.with_name(f"{path.name}.wctx.bak")
        try:
            shutil.copy2(path, bak)
        except OSError:
            pass
    atomic_write_text(path, content, private_mode=True)


# -- JSON Clients (Claude, Cursor, VS Code, Windsurf, Trae, OpenCode, Zed...) #


def _json_root_key_for_format(fmt: str) -> str:
    if fmt == "vscode-json":
        return "servers"
    if fmt == "opencode-json":
        return "mcp"
    if fmt == "zed-json":
        return "context_servers"
    return "mcpServers"


def _parse_json_mcp_entry(cfg: dict[str, Any], *, fmt: str = "standard-json") -> tuple[str, list[str], str, dict[str, Any] | None, str]:
    """Extract normalized `(cmd, args, url, headers, mode)` from any supported JSON MCP schema."""
    raw_cmd = cfg.get("command")
    if fmt == "opencode-json" and isinstance(raw_cmd, list):
        cmd = str(raw_cmd[0]) if raw_cmd else ""
        args = [str(x) for x in raw_cmd[1:] if isinstance(x, (str, int, float))]
    elif fmt == "zed-json" and isinstance(raw_cmd, dict):
        cmd = str(raw_cmd.get("path") or raw_cmd.get("command") or "")
        raw_args = raw_cmd.get("args") if isinstance(raw_cmd.get("args"), list) else cfg.get("args")
        args = [str(x) for x in (raw_args or []) if isinstance(x, (str, int, float))]
    else:
        cmd = str(raw_cmd or "")
        args = [str(x) for x in (cfg.get("args") or []) if isinstance(x, (str, int, float))]

    explicit_url = str(cfg.get("url") or cfg.get("httpUrl") or cfg.get("serverUrl") or "")
    url = explicit_url or _extract_url_from_args(args)
    hdrs = cfg.get("headers") if isinstance(cfg.get("headers"), dict) else None
    if explicit_url:
        mode = "http"
    elif "bridge" in args:
        mode = "bridge"
    elif _is_hub_serve_args(args):
        mode = "hub"
    elif _is_memory_serve_args(args):
        mode = "memory"
    elif _is_dingtalk_serve_args(args):
        mode = "dingtalk"
    else:
        mode = "stdio"
    return cmd, args, url, hdrs, mode


def _inspect_json_mcp_file(path: Path, *, fmt: str = "standard-json") -> tuple[dict[str, dict[str, Any]], int]:
    if not path.is_file():
        return {}, 0
    try:
        data = _load_json_lenient(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, 0
    if not isinstance(data, dict):
        return {}, 0
    root_key = _json_root_key_for_format(fmt)
    srvs = data.get(root_key)
    if not isinstance(srvs, dict):
        return {}, 0
    out: dict[str, dict[str, Any]] = {}
    other_count = 0
    for name, cfg in srvs.items():
        if not isinstance(cfg, dict):
            continue
        cmd, args, url, hdrs, mode = _parse_json_mcp_entry(cfg, fmt=fmt)
        if _is_wctx_entry(cmd, args, url, hdrs):
            out[str(name)] = {
                "server_name": str(name),
                "mode": mode,
                "command": cmd,
                "args": args,
                "url": url,
                "vault_path": _extract_vault_from_args(args),
            }
        else:
            other_count += 1
    return out, other_count


def _read_json_mcp_servers(path: Path, *, fmt: str = "standard-json") -> dict[str, dict[str, Any]]:
    return _inspect_json_mcp_file(path, fmt=fmt)[0]


def _build_json_server_entry(
    client_id: str,
    server_spec: dict[str, Any],
    *,
    cmd: str,
    base_args: list[str],
    kb_user: str,
    fmt: str | None = None,
) -> dict[str, Any]:
    eff_fmt = fmt or (CLIENT_BY_ID[client_id].format if client_id in CLIENT_BY_ID else "standard-json")
    mode = str(server_spec.get("mode") or "stdio")
    if mode == "http":
        url = str(server_spec["url"])
        token = str(server_spec.get("token") or "")
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if eff_fmt == "workbuddy-json" or client_id == "workbuddy":
            entry: dict[str, Any] = {"type": "streamable-http", "url": url}
            if headers:
                entry["headers"] = headers
            return entry
        if eff_fmt in {"claude-json", "vscode-json"} or client_id in {"claude", "vscode"}:
            entry = {"type": "http", "url": url}
            if headers:
                entry["headers"] = headers
            return entry
        if eff_fmt == "windsurf-json" or client_id == "windsurf":
            entry = {"serverUrl": url}
            if headers:
                entry["headers"] = headers
            return entry
        if eff_fmt == "gemini-json" or client_id == "qwen-code":
            entry = {"httpUrl": url}
            if headers:
                entry["headers"] = headers
            return entry
        if eff_fmt == "opencode-json" or client_id == "opencode":
            entry = {"type": "remote", "url": url, "enabled": True}
            if headers:
                entry["headers"] = headers
            return entry
        if client_id == "cline":
            entry = {"type": "streamableHttp", "url": url}
            if headers:
                entry["headers"] = headers
            return entry
        if eff_fmt == "http-json":
            entry = {"url": url}
            if headers:
                entry["headers"] = headers
            return entry
        # Cursor / Antigravity / Claude Desktop / Zed fallback via wctx bridge stdio
        b_args = [*base_args, "bridge", "--url", url]
        env_map: dict[str, str] = {"PYTHONUTF8": "1"}
        if client_id:
            env_map["WCTX_CLIENT"] = client_id
        if token:
            env_map["WCTX_TOKEN"] = token
        return {"command": cmd, "args": b_args, "env": env_map}

    if mode == "bridge":
        url = str(server_spec["url"])
        token = str(server_spec.get("token") or "")
        b_args = [*base_args, "bridge", "--url", url]
        env_map = {"PYTHONUTF8": "1"}
        if client_id:
            env_map["WCTX_CLIENT"] = client_id
        if token:
            env_map["WCTX_TOKEN"] = token
        if eff_fmt == "opencode-json":
            return {"type": "local", "command": [cmd, *b_args], "environment": env_map, "enabled": True}
        entry = {"command": cmd, "args": b_args, "env": env_map}
        if eff_fmt in {"claude-json", "workbuddy-json", "vscode-json"}:
            entry = {"type": "stdio", **entry}
        return entry

    if mode in {"hub", "memory", "dingtalk"}:
        m_args = _format_stdio_mode_args(base_args, server_spec)
        exp_user = explicit_kb_user()
        env_map = {"PYTHONUTF8": "1"}
        if mode == "dingtalk":
            env_map["DWS_ALLOW_SEND"] = "0"
        if exp_user:
            env_map["WCTX_USER"] = exp_user
        if client_id:
            env_map["WCTX_CLIENT"] = client_id
        if eff_fmt == "opencode-json":
            return {"type": "local", "command": [cmd, *m_args], "environment": env_map, "enabled": True}
        entry = {"command": cmd, "args": m_args, "env": env_map}
        if eff_fmt in {"claude-json", "workbuddy-json", "vscode-json"}:
            entry = {"type": "stdio", **entry}
        return entry

    # Default: local stdio `wctx serve --vault <path>`
    vault_path = str(Path(server_spec["vault_path"]).expanduser().resolve())
    s_args = [*base_args, "serve", "--vault", vault_path]
    env_map = {"WCTX_USER": kb_user, "PYTHONUTF8": "1"}
    if client_id:
        env_map["WCTX_CLIENT"] = client_id
    if eff_fmt == "opencode-json":
        return {"type": "local", "command": [cmd, *s_args], "environment": env_map, "enabled": True}
    entry = {"command": cmd, "args": s_args, "env": env_map}
    if eff_fmt in {"claude-json", "workbuddy-json", "vscode-json"}:
        entry = {"type": "stdio", **entry}
    return entry


def _patch_json_mcp_file(
    client_id: str,
    path: Path,
    desired_servers: list[dict[str, Any]],
    *,
    remove_unlisted_wctx: bool = True,
    fmt: str | None = None,
) -> dict[str, Any]:
    eff_fmt = fmt or (CLIENT_BY_ID[client_id].format if client_id in CLIENT_BY_ID else "standard-json")
    root_key = _json_root_key_for_format(eff_fmt)

    root: dict[str, Any] = {}
    if path.is_file():
        raw = path.read_text(encoding="utf-8").strip()
        if raw:
            loaded = _load_json_lenient(raw)
            if not isinstance(loaded, dict):
                raise ValueError(f"Expected JSON object root in {path}")
            root = loaded

    mcp_map = root.get(root_key)
    if not isinstance(mcp_map, dict):
        mcp_map = {}
        root[root_key] = mcp_map

    desired_names = {str(s["server_name"]).strip() for s in desired_servers if str(s.get("server_name") or "").strip()}
    removed: list[str] = []
    if remove_unlisted_wctx:
        for k in list(mcp_map.keys()):
            v = mcp_map.get(k)
            if isinstance(v, dict) and k not in desired_names:
                c_str, a_lst, u_str, hdrs, _ = _parse_json_mcp_entry(v, fmt=eff_fmt)
                if _is_wctx_entry(c_str, a_lst, u_str, hdrs):
                    mcp_map.pop(k, None)
                    removed.append(k)

    cmd, base_args = resolve_wctx_command(sandbox_safe=(client_id == "agy" and sys.platform == "darwin"))
    kb_user = default_kb_user()
    written: list[str] = []
    for s in desired_servers:
        sname = str(s["server_name"]).strip()
        if not sname:
            continue
        mcp_map[sname] = _build_json_server_entry(
            client_id,
            s,
            cmd=cmd,
            base_args=base_args,
            kb_user=kb_user,
            fmt=eff_fmt,
        )
        written.append(sname)

    serialized = json.dumps(root, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_with_backup(path, serialized)
    return {"path": str(path), "written": written, "removed": removed}


# -- Codex CLI (`~/.codex/config.toml`) ------------------------------------- #

_TOML_HEADER_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")


def _parse_toml_string_list(raw: str) -> list[str]:
    out: list[str] = []
    for m in re.finditer(r'"([^"\\]*(?:\\.[^"\\]*)*)"|\'([^\']*)\'', raw):
        if m.group(1) is not None:
            raw_dq = m.group(1)
            try:
                out.append(json.loads(f'"{raw_dq}"'))
            except ValueError:
                out.append(raw_dq.replace("\\\\", "\\").replace('\\"', '"'))
        else:
            out.append(m.group(2) or "")
    return out


def _inspect_codex_toml(path: Path) -> tuple[dict[str, dict[str, Any]], int]:
    if not path.is_file():
        return {}, 0
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}, 0

    sections: dict[str, list[str]] = {}
    cur: str | None = None
    for ln in lines:
        m = _TOML_HEADER_RE.match(ln)
        if m:
            cur = m.group(1).strip()
            sections.setdefault(cur, [])
            continue
        if cur is not None:
            sections[cur].append(ln)

    out: dict[str, dict[str, Any]] = {}
    other_count = 0
    for sec_name, body_lines in sections.items():
        if not sec_name.startswith("mcp_servers."):
            continue
        srv_part = sec_name[len("mcp_servers."):].strip().strip('"').strip("'")
        if "." in srv_part:
            continue
        cmd = ""
        args: list[str] = []
        url = ""
        for bln in body_lines:
            s = bln.strip()
            if s.startswith("command"):
                vals = _parse_toml_string_list(s.split("=", 1)[1] if "=" in s else "")
                cmd = vals[0] if vals else ""
            elif s.startswith("args") and "=" in s:
                args = _parse_toml_string_list(s.split("=", 1)[1])
            elif s.startswith("url") and "=" in s:
                vals = _parse_toml_string_list(s.split("=", 1)[1])
                url = vals[0] if vals else ""
        eff_url = url or _extract_url_from_args(args)
        if _is_wctx_entry(cmd, args, eff_url):
            if url:
                c_mode = "http"
            elif "bridge" in args:
                c_mode = "bridge"
            elif _is_hub_serve_args(args):
                c_mode = "hub"
            elif _is_memory_serve_args(args):
                c_mode = "memory"
            elif _is_dingtalk_serve_args(args):
                c_mode = "dingtalk"
            else:
                c_mode = "stdio"
            out[srv_part] = {
                "server_name": srv_part,
                "mode": c_mode,
                "command": cmd,
                "args": args,
                "url": eff_url,
                "vault_path": _extract_vault_from_args(args),
            }
        else:
            other_count += 1
    return out, other_count


def _read_codex_wctx_servers(path: Path) -> dict[str, dict[str, Any]]:
    return _inspect_codex_toml(path)[0]


def _format_codex_section(
    server_spec: dict[str, Any],
    *,
    cmd: str,
    base_args: list[str],
    kb_user: str,
) -> str:
    sname = str(server_spec["server_name"]).strip()
    hdr = f'[mcp_servers."{sname}"]' if not re.match(r"^[A-Za-z0-9_-]+$", sname) else f"[mcp_servers.{sname}]"
    mode = str(server_spec.get("mode") or "stdio")
    if mode in {"http", "bridge"}:
        url = str(server_spec["url"])
        token = str(server_spec.get("token") or "")
        b_args = [*base_args, "bridge", "--url", url]
        args_json = ", ".join(json.dumps(x, ensure_ascii=False) for x in b_args)
        env_items = [
            f'WCTX_CLIENT = "codex"',
            f'PYTHONUTF8 = "1"',
        ]
        if token:
            env_items.append(f"WCTX_TOKEN = {json.dumps(token, ensure_ascii=False)}")
        return f"{hdr}\ncommand = {json.dumps(cmd, ensure_ascii=False)}\nargs = [{args_json}]\nenv = {{ {', '.join(env_items)} }}\n"

    if mode in {"hub", "memory", "dingtalk"}:
        m_args = _format_stdio_mode_args(base_args, server_spec)
        args_json = ", ".join(json.dumps(x, ensure_ascii=False) for x in m_args)
        exp_user = explicit_kb_user()
        env_items = []
        if exp_user:
            env_items.append(f"WCTX_USER = {json.dumps(exp_user, ensure_ascii=False)}")
        if mode == "dingtalk":
            env_items.append('DWS_ALLOW_SEND = "0"')
        env_items.extend(['WCTX_CLIENT = "codex"', 'PYTHONUTF8 = "1"'])
        return (
            f"{hdr}\n"
            f"command = {json.dumps(cmd, ensure_ascii=False)}\n"
            f"args = [{args_json}]\n"
            f"env = {{ {', '.join(env_items)} }}\n"
        )

    vault_path = str(Path(server_spec["vault_path"]).expanduser().resolve())
    s_args = [*base_args, "serve", "--vault", vault_path]
    args_json = ", ".join(json.dumps(x, ensure_ascii=False) for x in s_args)
    return (
        f"{hdr}\n"
        f"command = {json.dumps(cmd, ensure_ascii=False)}\n"
        f"args = [{args_json}]\n"
        f"env = {{ WCTX_USER = {json.dumps(kb_user, ensure_ascii=False)}, WCTX_CLIENT = \"codex\", PYTHONUTF8 = \"1\" }}\n"
    )


def _patch_codex_toml(
    path: Path,
    desired_servers: list[dict[str, Any]],
    *,
    remove_unlisted_wctx: bool = True,
) -> dict[str, Any]:
    existing_wctx = _read_codex_wctx_servers(path)
    desired_names = {str(s["server_name"]).strip() for s in desired_servers if str(s.get("server_name") or "").strip()}
    drop_names = set(desired_names)
    removed: list[str] = []
    if remove_unlisted_wctx:
        for old_name in existing_wctx:
            if old_name not in desired_names:
                drop_names.add(old_name)
                removed.append(old_name)

    kept_lines: list[str] = []
    if path.is_file():
        lines = path.read_text(encoding="utf-8").splitlines()
        skipping = False
        for ln in lines:
            m = _TOML_HEADER_RE.match(ln)
            if m:
                sec = m.group(1).strip()
                if sec.startswith("mcp_servers."):
                    rest = sec[len("mcp_servers."):].strip()
                    head_key = rest.split(".", 1)[0].strip('"').strip("'")
                    skipping = head_key in drop_names
                else:
                    skipping = False
            if not skipping:
                kept_lines.append(ln)

    while kept_lines and not kept_lines[-1].strip():
        kept_lines.pop()

    cmd, base_args = resolve_wctx_command()
    kb_user = default_kb_user()
    new_blocks: list[str] = []
    written: list[str] = []
    for s in desired_servers:
        sname = str(s["server_name"]).strip()
        if not sname:
            continue
        new_blocks.append(_format_codex_section(s, cmd=cmd, base_args=base_args, kb_user=kb_user).rstrip())
        written.append(sname)

    parts: list[str] = []
    if kept_lines:
        parts.append("\n".join(kept_lines))
    if new_blocks:
        parts.append("\n\n".join(new_blocks))
    final_text = ("\n\n".join(parts) + "\n") if parts else ""
    _atomic_write_with_backup(path, final_text)
    return {"path": str(path), "written": written, "removed": removed}


# -- DeepSeek Harness (`~/.dsh/profiles/desktop/cordis.patch.yml`) ---------- #

_DSH_BEGIN_MARKER = "# >>> wiki-context managed mcp >>>"
_DSH_END_MARKER = "# <<< wiki-context managed mcp <<<"


def _unquote_yaml_scalar(val: str) -> str:
    s = val.split(" #", 1)[0].strip()
    if (s.startswith("'") and s.endswith("'")) or (s.startswith('"') and s.endswith('"')):
        return s[1:-1]
    return s


def _yaml_single_quote(val: str) -> str:
    return "'" + str(val).replace("'", "''") + "'"


def _inspect_dsh_yaml(path: Path, *, include_secrets: bool = False) -> tuple[dict[str, dict[str, Any]], int]:
    if not path.is_file():
        return {}, 0
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}, 0

    out: dict[str, dict[str, Any]] = {}
    other_count = 0
    i = 0
    n = len(lines)
    while i < n:
        m_id = re.match(r"^(\s*)-\s+id:\s*(.+)$", lines[i])
        if not m_id:
            i += 1
            continue
        indent = len(m_id.group(1))
        plugin_id = _unquote_yaml_scalar(m_id.group(2))
        block: list[str] = [lines[i]]
        j = i + 1
        while j < n:
            ln = lines[j]
            if ln.strip() and not ln.lstrip().startswith("#"):
                cur_ind = len(ln) - len(ln.lstrip())
                if cur_ind < indent or (cur_ind == indent and ln.lstrip().startswith("- ")):
                    break
            block.append(ln)
            j += 1

        block_text = "\n".join(block)
        if "dsh-mcp-client" in block_text:
            srv_name = ""
            cmd = ""
            url = ""
            token = ""
            version = 1
            args: list[str] = []
            in_args = False
            args_indent = 0
            for bln in block:
                st = bln.strip()
                if not st or st.startswith("#"):
                    continue
                cind = len(bln) - len(bln.lstrip())
                if in_args:
                    if cind > args_indent and st.startswith("- "):
                        args.append(_unquote_yaml_scalar(st[2:]))
                        continue
                    in_args = False
                if st.startswith("serverName:"):
                    srv_name = _unquote_yaml_scalar(st.split(":", 1)[1])
                elif st.startswith("command:"):
                    cmd = _unquote_yaml_scalar(st.split(":", 1)[1])
                elif st.startswith("url:"):
                    url = _unquote_yaml_scalar(st.split(":", 1)[1])
                elif st.startswith("WCTX_TOKEN:"):
                    token = _unquote_yaml_scalar(st.split(":", 1)[1])
                elif st.startswith(("WCTX_MCP_VERSION:", "KB_MCP_VERSION:")):
                    raw_v = _unquote_yaml_scalar(st.split(":", 1)[1])
                    if raw_v.isdigit():
                        version = int(raw_v)
                elif st.startswith("args:"):
                    rest = st.split(":", 1)[1].strip()
                    if rest.startswith("[") and rest.endswith("]"):
                        args = _parse_toml_string_list(rest)
                    else:
                        in_args = True
                        args_indent = cind

            eff_url = url or _extract_url_from_args(args)
            if srv_name and _is_wctx_entry(cmd, args, eff_url):
                if url:
                    d_mode = "http"
                elif "bridge" in args:
                    d_mode = "bridge"
                elif _is_hub_serve_args(args):
                    d_mode = "hub"
                elif _is_memory_serve_args(args):
                    d_mode = "memory"
                elif _is_dingtalk_serve_args(args):
                    d_mode = "dingtalk"
                else:
                    d_mode = "stdio"
                entry_obj: dict[str, Any] = {
                    "plugin_id": plugin_id,
                    "server_name": srv_name,
                    "mode": d_mode,
                    "command": cmd,
                    "args": args,
                    "url": eff_url,
                    "vault_path": _extract_vault_from_args(args),
                    "version": version,
                }
                if include_secrets and token:
                    entry_obj["token"] = token
                out[srv_name] = entry_obj
            else:
                other_count += 1
        i = j
    return out, other_count


def _read_dsh_wctx_servers(path: Path, *, include_secrets: bool = False) -> dict[str, dict[str, Any]]:
    return _inspect_dsh_yaml(path, include_secrets=include_secrets)[0]


def _render_dsh_managed_block(
    desired_servers: list[dict[str, Any]],
    *,
    existing: dict[str, dict[str, Any]],
    cmd: str,
    base_args: list[str],
    kb_user: str,
    dsh_plugin_file: Path | None = None,
) -> str:
    if not desired_servers:
        return ""
    lines = [_DSH_BEGIN_MARKER, "- insert:"]
    mem_cfg_dir = ""
    has_memory = False
    for s in desired_servers:
        sname = str(s["server_name"]).strip()
        if not sname:
            continue
        prev = existing.get(sname) or {}
        plugin_id = str(prev.get("plugin_id") or f"wctx-mcp-{sname}")
        next_ver = int(prev.get("version") or 0) + 1
        mode = str(s.get("mode") or "stdio")
        token = ""
        if mode in {"http", "bridge"}:
            url = str(s["url"])
            token = str(s.get("token") or "")
            s_args = [*base_args, "bridge", "--url", url]
        elif mode in {"hub", "memory", "dingtalk"}:
            if mode == "memory":
                has_memory = True
            s_args = _format_stdio_mode_args(base_args, s)
            cfg_dir = str(s.get("config_dir") or "").strip()
            if mode == "memory" and cfg_dir:
                mem_cfg_dir = cfg_dir
        else:
            vault_path = str(Path(s["vault_path"]).expanduser().resolve())
            s_args = [*base_args, "serve", "--vault", vault_path]

        lines.extend([
            f"    - id: {_yaml_single_quote(plugin_id)}",
            "      name: '@deepseek-ai/dsh-mcp-client'",
            "      config:",
            f"        serverName: {_yaml_single_quote(sname)}",
            "        transport: stdio",
            f"        command: {_yaml_single_quote(cmd)}",
            "        args:",
        ])
        for arg in s_args:
            lines.append(f"          - {_yaml_single_quote(arg)}")
        lines.append("        env:")
        if mode in {"hub", "memory", "dingtalk"}:
            exp_user = explicit_kb_user()
            if exp_user:
                lines.append(f"          WCTX_USER: {_yaml_single_quote(exp_user)}")
            if mode == "dingtalk":
                lines.append("          DWS_ALLOW_SEND: '0'")
        else:
            lines.append(f"          WCTX_USER: {_yaml_single_quote(kb_user)}")
        lines.extend([
            "          WCTX_CLIENT: 'dsh'",
            "          PYTHONUTF8: '1'",
        ])
        if token:
            lines.append(f"          WCTX_TOKEN: {_yaml_single_quote(token)}")
        lines.extend([
            f"          WCTX_MCP_VERSION: '{next_ver}' # Auto-bumped by wiki-context console for hot reload",
            "        failOnStartupError: false",
        ])
    if has_memory and dsh_plugin_file is not None:
        plugin_ver = max((int(v.get("version") or 0) for v in existing.values()), default=0) + 1
        hook_args = [*base_args, "hook", "dsh"]
        if mem_cfg_dir:
            hook_args.extend(["--config-dir", mem_cfg_dir])
        lines.extend([
            "    - id: 'wctx-memory-bootstrap'",
            f"      name: {_yaml_single_quote(f'{dsh_plugin_file.as_uri()}?v={plugin_ver}')}",
            "      config:",
            f"        command: {_yaml_single_quote(cmd)}",
            "        args:",
        ])
        for arg in hook_args:
            lines.append(f"          - {_yaml_single_quote(arg)}")
        lines.append("        timeoutMs: 2000")
    lines.append(_DSH_END_MARKER)
    return "\n".join(lines)


def _patch_dsh_yaml(
    path: Path,
    desired_servers: list[dict[str, Any]],
    *,
    remove_unlisted_wctx: bool = True,
    dsh_plugin_file: Path | None = None,
) -> dict[str, Any]:
    existing = _read_dsh_wctx_servers(path, include_secrets=True)
    desired_names = {str(s["server_name"]).strip() for s in desired_servers if str(s.get("server_name") or "").strip()}

    merged_list = list(desired_servers)
    removed: list[str] = []
    if not remove_unlisted_wctx:
        for old_name, old_info in existing.items():
            if old_name not in desired_names:
                if old_info.get("mode") in {"memory", "hub", "dingtalk"}:
                    cfg_dir = _extract_config_dir_from_args(list(old_info.get("args") or ()))
                    spec_m: dict[str, Any] = {"server_name": old_name, "mode": str(old_info.get("mode"))}
                    if cfg_dir:
                        spec_m["config_dir"] = cfg_dir
                    if old_info.get("mode") == "dingtalk":
                        dws_home = _extract_dws_home_from_args(list(old_info.get("args") or ()))
                        if dws_home:
                            spec_m["dws_home"] = dws_home
                    merged_list.append(spec_m)
                elif old_info.get("mode") in {"bridge", "http"} and old_info.get("url"):
                    merged_list.append({
                        "server_name": old_name,
                        "mode": str(old_info.get("mode")),
                        "url": str(old_info.get("url")),
                        "token": str(old_info.get("token") or ""),
                    })
                elif old_info.get("vault_path"):
                    merged_list.append({"server_name": old_name, "mode": "stdio", "vault_path": old_info["vault_path"]})
    else:
        removed = [k for k in existing if k not in desired_names]

    raw_text = path.read_text(encoding="utf-8") if path.is_file() else ""
    cmd, base_args = resolve_wctx_command()
    kb_user = default_kb_user()
    managed_block = _render_dsh_managed_block(
        merged_list,
        existing=existing,
        cmd=cmd,
        base_args=base_args,
        kb_user=kb_user,
        dsh_plugin_file=dsh_plugin_file,
    )

    if _DSH_BEGIN_MARKER in raw_text and _DSH_END_MARKER in raw_text:
        b_idx = raw_text.index(_DSH_BEGIN_MARKER)
        e_idx = raw_text.index(_DSH_END_MARKER) + len(_DSH_END_MARKER)
        prefix = raw_text[:b_idx].rstrip("\n")
        suffix = raw_text[e_idx:].lstrip("\n")
        parts = [p for p in (prefix, managed_block, suffix) if p]
        new_text = "\n\n".join(parts) + "\n"
    else:
        # Strip any legacy `- insert:` block whose entries are exclusively wctx/kb_mcp
        lines = raw_text.splitlines()
        cleaned_lines: list[str] = []
        insert_pos: int | None = None
        i = 0
        n = len(lines)
        while i < n:
            ln = lines[i]
            if re.match(r"^- insert:\s*$", ln):
                j = i + 1
                while j < n:
                    nxt = lines[j]
                    if nxt.strip() and not nxt.lstrip().startswith("#") and (len(nxt) - len(nxt.lstrip())) == 0:
                        break
                    j += 1
                chunk = "\n".join(lines[i:j])
                has_mcp = "dsh-mcp-client" in chunk
                # Check every `- id:` inside this `- insert:` chunk
                sub_ids = re.findall(r"^\s+-\s+id:\s*(.+)$", chunk, flags=re.M)
                wctx_like = ("wctx" in chunk or "kb_mcp.py" in chunk or "wiki_context" in chunk)
                other_mcp = any(
                    not any(tag in _unquote_yaml_scalar(sid) for tag in ("kb", "wctx", "wiki"))
                    for sid in sub_ids
                )
                if has_mcp and wctx_like and not other_mcp:
                    # Also drop immediate preceding comment banner if it describes LLM Wiki
                    if cleaned_lines and cleaned_lines[-1].lstrip().startswith("#") and (
                        "Wiki" in cleaned_lines[-1] or "知识库" in cleaned_lines[-1]
                    ):
                        cleaned_lines.pop()
                    if insert_pos is None:
                        insert_pos = len(cleaned_lines)
                    i = j
                    continue
            cleaned_lines.append(ln)
            i += 1

        if insert_pos is None:
            # Prefer inserting right before `- id: preset-ptc` if present, else append
            for idx, ln in enumerate(cleaned_lines):
                if ln.strip().startswith("# >>> dsh preset-ptc") or re.match(r"^- id:\s*preset-ptc\b", ln.strip()):
                    insert_pos = idx
                    break
            if insert_pos is None:
                insert_pos = len(cleaned_lines)

        before = "\n".join(cleaned_lines[:insert_pos]).rstrip("\n")
        after = "\n".join(cleaned_lines[insert_pos:]).lstrip("\n")
        parts = [p for p in (before, managed_block, after) if p]
        new_text = ("\n\n".join(parts) + "\n") if parts else ""

    _atomic_write_with_backup(path, new_text)
    written = [str(s["server_name"]).strip() for s in merged_list if str(s.get("server_name") or "").strip()]
    return {"path": str(path), "written": written, "removed": removed}


# -- Hermes Agent (`~/.hermes/config.yaml`) --------------------------------- #


def _parse_yaml_scalar(raw: str) -> str:
    """Parse a single-line YAML scalar (single-quoted, double-quoted, or bare with inline comment)."""
    s = (raw or "").strip()
    if not s:
        return ""
    if s.startswith("'"):
        buf: list[str] = []
        i = 1
        n = len(s)
        while i < n:
            ch = s[i]
            if ch == "'":
                if i + 1 < n and s[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                return "".join(buf)
            buf.append(ch)
            i += 1
        return "".join(buf)
    if s.startswith('"'):
        i = 1
        n = len(s)
        while i < n:
            ch = s[i]
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quoted = s[: i + 1]
                try:
                    return str(json.loads(quoted))
                except ValueError:
                    return s[1:i].replace('\\"', '"').replace("\\\\", "\\")
            i += 1
        return s[1:]
    return re.split(r"\s+#", s, maxsplit=1)[0].strip()


def _yaml_key(name: str) -> str:
    if re.match(r"^[A-Za-z0-9_-]+$", name):
        return name
    return _yaml_single_quote(name)


def _split_yaml_inline_items(inner: str) -> list[str]:
    """Split comma-separated items inside inline YAML `[...]` or `{...}` respecting quotes."""
    items: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if quote == "'":
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and inner[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if quote == '"':
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(inner[i + 1])
                i += 2
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == ",":
            tok = "".join(buf).strip()
            if tok:
                items.append(tok)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _extract_yaml_bracket_inner(raw: str, open_ch: str, close_ch: str) -> str | None:
    s = (raw or "").strip()
    if not s.startswith(open_ch):
        return None
    quote: str | None = None
    depth = 0
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if quote == "'":
            if ch == "'":
                if i + 1 < n and s[i + 1] == "'":
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return s[1:i]
        i += 1
    return None


def _parse_yaml_inline_list(raw: str) -> list[str]:
    inner = _extract_yaml_bracket_inner(raw, "[", "]")
    if inner is None:
        return []
    return [_parse_yaml_scalar(item) for item in _split_yaml_inline_items(inner)]


def _parse_yaml_mapping_line(stripped: str) -> tuple[str, str] | None:
    """Parse `key: value` from a stripped YAML mapping line (rejecting `- list` items)."""
    s = stripped.strip()
    if not s or s.startswith("#") or s == "-" or s.startswith("- "):
        return None
    if s.startswith("'"):
        buf: list[str] = []
        i = 1
        n = len(s)
        while i < n:
            ch = s[i]
            if ch == "'":
                if i + 1 < n and s[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                rest = s[i + 1 :].lstrip()
                if rest.startswith(":") and (len(rest) == 1 or rest[1].isspace()):
                    return "".join(buf), rest[1:].strip()
                return None
            buf.append(ch)
            i += 1
        return None
    if s.startswith('"'):
        i = 1
        n = len(s)
        while i < n:
            ch = s[i]
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                key = _parse_yaml_scalar(s[: i + 1])
                rest = s[i + 1 :].lstrip()
                if rest.startswith(":") and (len(rest) == 1 or rest[1].isspace()):
                    return key, rest[1:].strip()
                return None
            i += 1
        return None
    m = re.match(r"^([^:\s][^:]*?)\s*:(?:\s+(.*)|)$", s)
    if not m:
        return None
    return m.group(1).strip(), (m.group(2) or "").strip()


def _parse_yaml_inline_map(raw: str) -> dict[str, str]:
    inner = _extract_yaml_bracket_inner(raw, "{", "}")
    if inner is None:
        return {}
    out: dict[str, str] = {}
    for item in _split_yaml_inline_items(inner):
        parsed = _parse_yaml_mapping_line(item)
        if parsed:
            k, v = parsed
            out[k] = _parse_yaml_scalar(v)
    return out


def _locate_hermes_mcp_section(lines: list[str]) -> tuple[int, int, int, str] | None:
    """Locate the top-level `mcp_servers:` section in Hermes `config.yaml`.

    Returns `(header_idx, section_end, entry_indent, inline_rest)` or `None`.
    Trailing blank lines and column-0 comment banners after `mcp_servers:` are left outside `section_end`.
    """
    header_idx: int | None = None
    inline_rest = ""
    for idx, ln in enumerate(lines):
        if ln.startswith((" ", "\t", "#")) or not ln.strip():
            continue
        m = re.match(r"^mcp_servers\s*:(?:\s+(.*)|)$", ln)
        if m:
            header_idx = idx
            inline_rest = (m.group(1) or "").strip()
            break
    if header_idx is None:
        return None

    last_content_idx = header_idx
    entry_indent: int | None = None
    n = len(lines)
    for j in range(header_idx + 1, n):
        ln = lines[j]
        st = ln.strip()
        ind = len(ln) - len(ln.lstrip(" "))
        if not st:
            continue
        if st.startswith("#"):
            if ind > 0:
                last_content_idx = j
            continue
        if ind == 0:
            break
        if entry_indent is None:
            entry_indent = ind
        last_content_idx = j

    return header_idx, last_content_idx + 1, (entry_indent or 2), inline_rest


def _split_hermes_server_entries(
    body_lines: list[str],
    entry_indent: int,
) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """Split `mcp_servers:` body lines into `(leading_lines, [(server_name, entry_lines), ...])`."""
    leading_lines: list[str] = []
    entries: list[tuple[str, list[str]]] = []
    cur_name: str | None = None
    cur_lines: list[str] = []

    for ln in body_lines:
        st = ln.strip()
        ind = len(ln) - len(ln.lstrip(" "))
        if st and not st.startswith("#") and ind == entry_indent:
            parsed = _parse_yaml_mapping_line(st)
            if parsed is not None:
                if cur_name is not None:
                    entries.append((cur_name, cur_lines))
                cur_name = parsed[0]
                cur_lines = [ln]
                continue
        if cur_name is None:
            leading_lines.append(ln)
        else:
            cur_lines.append(ln)

    if cur_name is not None:
        entries.append((cur_name, cur_lines))
    return leading_lines, entries


def _parse_hermes_server_entry(
    srv_name: str,
    entry_lines: list[str],
    entry_indent: int,
) -> dict[str, Any]:
    cmd = ""
    url = ""
    args: list[str] = []
    headers: dict[str, str] = {}
    env_map: dict[str, str] = {}

    field_indent: int | None = None
    for ln in entry_lines[1:]:
        st = ln.strip()
        if not st or st.startswith("#"):
            continue
        ind = len(ln) - len(ln.lstrip(" "))
        if ind > entry_indent:
            field_indent = ind
            break

    in_list = False
    in_map: dict[str, str] | None = None
    sub_indent = 0
    if field_indent is not None:
        for ln in entry_lines[1:]:
            st = ln.strip()
            if not st or st.startswith("#"):
                continue
            cind = len(ln) - len(ln.lstrip(" "))
            if in_list:
                if cind >= sub_indent and st.startswith("- "):
                    args.append(_parse_yaml_scalar(st[2:]))
                    continue
                if cind > sub_indent:
                    continue
                in_list = False
            if in_map is not None:
                if cind > sub_indent:
                    kv = _parse_yaml_mapping_line(st)
                    if kv:
                        in_map[kv[0]] = _parse_yaml_scalar(kv[1])
                    continue
                in_map = None

            if cind == field_indent:
                kv = _parse_yaml_mapping_line(st)
                if kv is None:
                    continue
                key, rest = kv
                rest_clean = re.split(r"(?:^|\s)#", rest, maxsplit=1)[0].strip() if rest else ""
                if key == "command":
                    cmd = _parse_yaml_scalar(rest)
                elif key == "url":
                    url = _parse_yaml_scalar(rest)
                elif key == "args":
                    if rest.lstrip().startswith("["):
                        args = _parse_yaml_inline_list(rest)
                    elif not rest_clean:
                        in_list = True
                        sub_indent = cind
                elif key == "headers":
                    if rest.lstrip().startswith("{"):
                        headers.update(_parse_yaml_inline_map(rest))
                    elif not rest_clean:
                        in_map = headers
                        sub_indent = cind
                elif key == "env":
                    if rest.lstrip().startswith("{"):
                        env_map.update(_parse_yaml_inline_map(rest))
                    elif not rest_clean:
                        in_map = env_map
                        sub_indent = cind

    eff_url = url or _extract_url_from_args(args)
    is_wctx = _is_wctx_entry(cmd, args, eff_url, headers or None)
    if url:
        h_mode = "http"
    elif "bridge" in args:
        h_mode = "bridge"
    elif _is_hub_serve_args(args):
        h_mode = "hub"
    elif _is_memory_serve_args(args):
        h_mode = "memory"
    elif _is_dingtalk_serve_args(args):
        h_mode = "dingtalk"
    else:
        h_mode = "stdio"

    return {
        "server_name": srv_name,
        "mode": h_mode,
        "command": cmd,
        "args": args,
        "url": eff_url,
        "vault_path": _extract_vault_from_args(args),
        "is_wctx": is_wctx,
    }


def _inspect_hermes_yaml(path: Path) -> tuple[dict[str, dict[str, Any]], int]:
    if not path.is_file():
        return {}, 0
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}, 0

    located = _locate_hermes_mcp_section(lines)
    if located is None:
        return {}, 0
    header_idx, section_end, entry_indent, inline_rest = located
    inline_clean = re.split(r"(?:^|\s)#", inline_rest, maxsplit=1)[0].strip() if inline_rest else ""
    if inline_clean in {"{}", "null", "~"} and section_end <= header_idx + 1:
        return {}, 0

    _, entries = _split_hermes_server_entries(lines[header_idx + 1 : section_end], entry_indent)
    out: dict[str, dict[str, Any]] = {}
    other_count = 0
    for srv_name, entry_lines in entries:
        info = _parse_hermes_server_entry(srv_name, entry_lines, entry_indent)
        if info.pop("is_wctx", False):
            out[srv_name] = info
        else:
            other_count += 1
    return out, other_count


def _format_hermes_server_entry(
    server_spec: dict[str, Any],
    *,
    cmd: str,
    base_args: list[str],
    kb_user: str,
    entry_indent: int = 2,
) -> list[str]:
    sname = str(server_spec["server_name"]).strip()
    ind = " " * entry_indent
    ind2 = ind + "  "
    ind3 = ind + "    "
    lines: list[str] = [f"{ind}{_yaml_key(sname)}:"]

    mode = str(server_spec.get("mode") or "stdio")
    if mode == "http":
        url = str(server_spec["url"])
        token = str(server_spec.get("token") or "")
        lines.append(f"{ind2}url: {_yaml_single_quote(url)}")
        if token:
            lines.append(f"{ind2}headers:")
            lines.append(f"{ind3}Authorization: {_yaml_single_quote(f'Bearer {token}')}")
        return lines

    if mode == "bridge":
        url = str(server_spec["url"])
        token = str(server_spec.get("token") or "")
        s_args = [*base_args, "bridge", "--url", url]
        env_pairs: list[tuple[str, str]] = [
            ("WCTX_CLIENT", "hermes"),
            ("PYTHONUTF8", "1"),
        ]
        if token:
            env_pairs.append(("WCTX_TOKEN", token))
    elif mode in {"hub", "memory", "dingtalk"}:
        s_args = _format_stdio_mode_args(base_args, server_spec)
        env_pairs = []
        exp_user = explicit_kb_user()
        if exp_user:
            env_pairs.append(("WCTX_USER", exp_user))
        if mode == "dingtalk":
            env_pairs.append(("DWS_ALLOW_SEND", "0"))
        env_pairs.extend([
            ("WCTX_CLIENT", "hermes"),
            ("PYTHONUTF8", "1"),
        ])
    else:
        vault_path = str(Path(server_spec["vault_path"]).expanduser().resolve())
        s_args = [*base_args, "serve", "--vault", vault_path]
        env_pairs = [
            ("WCTX_USER", kb_user),
            ("WCTX_CLIENT", "hermes"),
            ("PYTHONUTF8", "1"),
        ]

    lines.append(f"{ind2}command: {_yaml_single_quote(cmd)}")
    lines.append(f"{ind2}args:")
    for arg in s_args:
        lines.append(f"{ind3}- {_yaml_single_quote(arg)}")
    lines.append(f"{ind2}env:")
    for ek, ev in env_pairs:
        lines.append(f"{ind3}{ek}: {_yaml_single_quote(ev)}")
    return lines


def _render_hermes_snippet(
    desired_servers: list[dict[str, Any]],
    *,
    cmd: str,
    base_args: list[str],
    kb_user: str,
) -> str:
    lines: list[str] = []
    for s in desired_servers:
        sname = str(s.get("server_name") or "").strip()
        if not sname:
            continue
        lines.extend(
            _format_hermes_server_entry(
                s,
                cmd=cmd,
                base_args=base_args,
                kb_user=kb_user,
                entry_indent=2,
            )
        )
    if not lines:
        return "mcp_servers: {}"
    return "mcp_servers:\n" + "\n".join(lines)


def _patch_hermes_yaml(
    path: Path,
    desired_servers: list[dict[str, Any]],
    *,
    remove_unlisted_wctx: bool = True,
) -> dict[str, Any]:
    raw_text = path.read_text(encoding="utf-8") if path.is_file() else ""
    lines = raw_text.splitlines() if raw_text else []

    desired_by_name: dict[str, dict[str, Any]] = {}
    for s in desired_servers:
        sname = str(s.get("server_name") or "").strip()
        if sname:
            desired_by_name[sname] = s

    cmd, base_args = resolve_wctx_command()
    kb_user = default_kb_user()
    located = _locate_hermes_mcp_section(lines)

    written: list[str] = []
    removed: list[str] = []

    if located is not None:
        header_idx, section_end, entry_indent, _ = located
        prefix_lines = lines[:header_idx]
        suffix_lines = lines[section_end:]
        leading_lines, existing_entries = _split_hermes_server_entries(
            lines[header_idx + 1 : section_end],
            entry_indent,
        )

        emitted: set[str] = set()
        rebuilt_entry_lines: list[str] = []
        for srv_name, entry_lines in existing_entries:
            info = _parse_hermes_server_entry(srv_name, entry_lines, entry_indent)
            is_wctx = bool(info.get("is_wctx"))
            if srv_name in desired_by_name:
                rebuilt_entry_lines.extend(
                    _format_hermes_server_entry(
                        desired_by_name[srv_name],
                        cmd=cmd,
                        base_args=base_args,
                        kb_user=kb_user,
                        entry_indent=entry_indent,
                    )
                )
                emitted.add(srv_name)
                written.append(srv_name)
            elif is_wctx and remove_unlisted_wctx:
                removed.append(srv_name)
            else:
                rebuilt_entry_lines.extend(entry_lines)

        for sname, spec_item in desired_by_name.items():
            if sname in emitted:
                continue
            rebuilt_entry_lines.extend(
                _format_hermes_server_entry(
                    spec_item,
                    cmd=cmd,
                    base_args=base_args,
                    kb_user=kb_user,
                    entry_indent=entry_indent,
                )
            )
            written.append(sname)

        if not rebuilt_entry_lines and not any(ln.strip() for ln in leading_lines):
            section_lines = ["mcp_servers: {}"]
        else:
            section_lines = ["mcp_servers:", *leading_lines, *rebuilt_entry_lines]

        all_lines = [*prefix_lines, *section_lines, *suffix_lines]
        new_text = "\n".join(all_lines).rstrip("\n") + "\n"
    else:
        if not desired_by_name:
            return {"path": str(path), "written": [], "removed": []}
        snippet = _render_hermes_snippet(
            list(desired_by_name.values()),
            cmd=cmd,
            base_args=base_args,
            kb_user=kb_user,
        )
        written = list(desired_by_name.keys())
        base = raw_text.rstrip("\n")
        new_text = (base + "\n\n" + snippet + "\n") if base else (snippet + "\n")

    _atomic_write_with_backup(path, new_text)
    return {"path": str(path), "written": written, "removed": removed}


# -- Public Inspection, Sync & Snippet Generation API ----------------------- #


def inspect_client(spec: ClientSpec, *, home: Path | None = None) -> dict[str, Any]:
    """Inspect one supported AI client and return its installation & configured MCP status."""
    from .agent_triggers import inspect_client_triggers

    cpath = spec.config_path(home)
    installed, detected_via = spec.detect_installation(home)
    if spec.format == "dsh-yaml":
        servers, other_count = _inspect_dsh_yaml(cpath)
    elif spec.format == "hermes-yaml":
        servers, other_count = _inspect_hermes_yaml(cpath)
    elif spec.format == "codex-toml":
        servers, other_count = _inspect_codex_toml(cpath)
    else:
        servers, other_count = _inspect_json_mcp_file(cpath, fmt=spec.format)

    command_issues: list[str] = []
    for sname, sinfo in servers.items():
        scmd = str(sinfo.get("command") or "").strip()
        if sinfo.get("mode") == "http":
            continue
        if not scmd:
            command_issues.append(f"{sname}: missing command")
        elif _is_relocatable_app_bundle_path(scmd):
            command_issues.append(f"{sname}: points inside .app bundle ({scmd})")
        elif not (Path(scmd).is_file() or shutil.which(scmd)):
            command_issues.append(f"{sname}: command not found ({scmd})")

    trig_info = inspect_client_triggers(spec.id, home=home)
    return {
        "id": spec.id,
        "name": spec.name,
        "vendor": spec.vendor,
        "category": spec.category,
        "format": spec.format,
        "description": spec.description,
        "installed": installed,
        "detected_via": detected_via,
        "config_path": str(cpath),
        "config_exists": cpath.is_file(),
        "configured_servers": servers,
        "wctx_server_count": len(servers),
        "other_mcp_count": other_count,
        "command_ok": len(command_issues) == 0,
        "command_issues": command_issues,
        "triggers_supported": bool(trig_info.get("supported")),
        "triggers_configured": bool(trig_info.get("configured")),
        "trigger_items": list(trig_info.get("items") or ()),
    }


def inspect_all_clients(*, home: Path | None = None) -> list[dict[str, Any]]:
    """Inspect all supported AI clients and return their installation & configured MCP status."""
    return [inspect_client(spec, home=home) for spec in CLIENT_SPECS]


def discover_vaults_from_clients(*, home: Path | None = None) -> list[dict[str, str]]:
    """Discover existing local vaults already mounted in any local AI client config."""
    found: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    for client in inspect_all_clients(home=home):
        for sname, info in client["configured_servers"].items():
            if info.get("mode") in {"hub", "memory", "dingtalk"}:
                continue
            vp = str(info.get("vault_path") or "").strip()
            if not vp:
                continue
            resolved = str(Path(vp).expanduser().resolve())
            if resolved in seen_paths or not Path(resolved).is_dir():
                continue
            seen_paths.add(resolved)
            found.append({"id": sname, "path": resolved, "discovered_from": client["id"]})
    return found


def _sync_magpie_library_if_present(
    home: Path | None,
    desired_servers: list[dict[str, Any]],
    *,
    remove_unlisted_wctx: bool = True,
) -> bool:
    """Keep `~/.config/magpie/library.json` in sync if Magpie MCP manager is present."""
    h = (home or Path.home()).expanduser().resolve()
    magpie_path = h / ".config" / "magpie" / "library.json"
    if not magpie_path.is_file():
        return False
    try:
        old_raw = magpie_path.read_text(encoding="utf-8")
        lib = json.loads(old_raw)
    except (OSError, ValueError):
        return False
    if not isinstance(lib, dict) or not isinstance(lib.get("mcp"), list):
        return False

    mcp_list = lib["mcp"]
    desired_names = [
        str(s["server_name"]).strip()
        for s in desired_servers
        if str(s.get("server_name") or "").strip()
    ]
    desired_set = set(desired_names)

    old_wctx_names: set[str] = set()
    inherited_agents: list[str] = []
    for item in mcp_list:
        if not isinstance(item, dict):
            continue
        c_str = str(item.get("command") or "")
        a_lst = [str(x) for x in (item.get("args") or []) if isinstance(x, (str, int, float))]
        u_str = str(item.get("url") or "") or _extract_url_from_args(a_lst)
        hdrs = item.get("headers") if isinstance(item.get("headers"), dict) else None
        if _is_wctx_entry(c_str, a_lst, u_str, hdrs):
            nm = str(item.get("name") or "").strip()
            if nm:
                old_wctx_names.add(nm)
            for ag in item.get("agents") or []:
                ag_s = str(ag).strip()
                if ag_s and ag_s not in inherited_agents:
                    inherited_agents.append(ag_s)

    if not inherited_agents:
        inherited_agents = ["agy", "claude", "codex", "cursor"]

    cmd, base_args = resolve_wctx_command()
    kb_user = default_kb_user()

    new_wctx_entries: list[dict[str, Any]] = []
    for s in desired_servers:
        sname = str(s.get("server_name") or "").strip()
        if not sname:
            continue
        base_entry = _build_json_server_entry("", s, cmd=cmd, base_args=base_args, kb_user=kb_user)
        new_wctx_entries.append({
            "name": sname,
            "transport": "stdio",
            **base_entry,
            "agents": list(inherited_agents),
            "local": True,
        })

    rebuilt_mcp: list[Any] = []
    inserted = False
    for item in mcp_list:
        if not isinstance(item, dict):
            rebuilt_mcp.append(item)
            continue
        nm = str(item.get("name") or "").strip()
        is_old_wctx = nm in old_wctx_names or nm in desired_set
        if is_old_wctx:
            if not inserted:
                rebuilt_mcp.extend(new_wctx_entries)
                inserted = True
            if not remove_unlisted_wctx and nm not in desired_set:
                rebuilt_mcp.append(item)
            continue
        rebuilt_mcp.append(item)
    if not inserted:
        rebuilt_mcp.extend(new_wctx_entries)
    lib["mcp"] = rebuilt_mcp

    applied = lib.get("applied")
    if isinstance(applied, dict) and (old_wctx_names or desired_set):
        target_old = old_wctx_names | desired_set
        for ag_cfg in applied.values():
            if not isinstance(ag_cfg, dict) or not isinstance(ag_cfg.get("mcp"), list):
                continue
            cur_list = [str(x) for x in ag_cfg["mcp"]]
            if not any(x in target_old for x in cur_list):
                continue
            updated_list: list[str] = []
            put_desired = False
            for x in cur_list:
                if x in target_old:
                    if not put_desired:
                        for dn in desired_names:
                            if dn not in updated_list:
                                updated_list.append(dn)
                        put_desired = True
                    if not remove_unlisted_wctx and x not in desired_set and x not in updated_list:
                        updated_list.append(x)
                elif x not in updated_list:
                    updated_list.append(x)
            ag_cfg["mcp"] = updated_list

    new_raw = json.dumps(lib, ensure_ascii=False, indent=2) + "\n"
    if new_raw != old_raw:
        _atomic_write_with_backup(magpie_path, new_raw)
    return True


def preview_client_mcp_diff(
    client_id: str,
    desired_servers: list[dict[str, Any]],
    *,
    remove_unlisted_wctx: bool = True,
    home: Path | None = None,
) -> dict[str, list[str]]:
    """Compute `{will_add, will_keep, will_remove}` for a client sync without mutating disk."""
    spec = CLIENT_BY_ID.get(client_id)
    if spec is None:
        raise ValueError(f"Unsupported client '{client_id}'; choose from {list(CLIENT_BY_ID)}")
    cur = inspect_client(spec, home=home).get("configured_servers") or {}
    cur_names = {str(k) for k in cur.keys()}
    desired_names = [
        str(s["server_name"]).strip()
        for s in desired_servers
        if isinstance(s, dict) and str(s.get("server_name") or "").strip()
    ]
    desired_set = set(desired_names)
    will_add = [n for n in desired_names if n not in cur_names]
    will_keep = [n for n in desired_names if n in cur_names]
    will_remove = sorted(k for k in cur_names if k not in desired_set) if remove_unlisted_wctx else []
    if not remove_unlisted_wctx:
        for k in sorted(cur_names - desired_set):
            if k not in will_keep:
                will_keep.append(k)
    return {
        "will_add": will_add,
        "will_keep": will_keep,
        "will_remove": will_remove,
    }


def sync_client_mcp_config(
    client_id: str,
    desired_servers: list[dict[str, Any]],
    *,
    remove_unlisted_wctx: bool = True,
    home: Path | None = None,
    sync_magpie: bool = True,
    sync_triggers: bool = True,
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Atomically write `desired_servers` into the specified client's MCP configuration file."""
    spec = CLIENT_BY_ID.get(client_id)
    if spec is None:
        raise ValueError(f"Unsupported client '{client_id}'; choose from {list(CLIENT_BY_ID)}")
    cpath = spec.config_path(home)
    trig_res: dict[str, Any] | None = None
    if sync_triggers:
        from .agent_triggers import sync_client_triggers

        cmd, base_args = resolve_wctx_command()
        pure_remote = bool(desired_servers) and all(
            str(s.get("mode") or "").strip().lower() in {"http", "bridge"}
            for s in desired_servers
        )
        has_console_catalog = bool(
            config_dir and (Path(config_dir).expanduser() / "console.json").is_file()
        )
        if desired_servers and not remove_unlisted_wctx and (not pure_remote or has_console_catalog):
            # Partial update (e.g. single remote vault token refresh or auto-discovered vault):
            # preserve full catalog in rules/skills whenever console.json is present.
            trig_res = sync_client_triggers(
                spec.id,
                desired_servers,
                cmd=cmd,
                base_args=base_args,
                home=home,
                config_dir=config_dir,
                prefer_console_catalog=True,
            )
        else:
            trig_res = sync_client_triggers(
                spec.id,
                desired_servers,
                cmd=cmd,
                base_args=base_args,
                home=home,
                config_dir=config_dir,
            )
    if spec.format == "dsh-yaml":
        from .agent_triggers import dsh_plugin_path

        plugin_file = dsh_plugin_path(config_dir)
        res = _patch_dsh_yaml(
            cpath,
            desired_servers,
            remove_unlisted_wctx=remove_unlisted_wctx,
            dsh_plugin_file=plugin_file,
        )
        h = (home or Path.home()).expanduser().resolve()
        web_cpath = h / ".dsh" / "profiles" / "web" / "cordis.patch.yml"
        if web_cpath != cpath and web_cpath.is_file():
            _patch_dsh_yaml(
                web_cpath,
                desired_servers,
                remove_unlisted_wctx=remove_unlisted_wctx,
                dsh_plugin_file=plugin_file,
            )
            res["mirrored_web_path"] = str(web_cpath)
    elif spec.format == "hermes-yaml":
        res = _patch_hermes_yaml(cpath, desired_servers, remove_unlisted_wctx=remove_unlisted_wctx)
    elif spec.format == "codex-toml":
        res = _patch_codex_toml(cpath, desired_servers, remove_unlisted_wctx=remove_unlisted_wctx)
    else:
        res = _patch_json_mcp_file(
            spec.id,
            cpath,
            desired_servers,
            remove_unlisted_wctx=remove_unlisted_wctx,
            fmt=spec.format,
        )
    if sync_magpie and desired_servers and _sync_magpie_library_if_present(
        home, desired_servers, remove_unlisted_wctx=remove_unlisted_wctx
    ):
        res["magpie_library_synced"] = True
    if trig_res is not None:
        res["triggers"] = trig_res
    return {"client_id": spec.id, "client_name": spec.name, **res}


def disconnect_client_mcp_config(
    client_id: str,
    *,
    home: Path | None = None,
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Remove all `wiki-context` entries from one client without disturbing other MCPs or Magpie."""
    spec = CLIENT_BY_ID.get(client_id)
    if spec is None:
        raise ValueError(f"Unsupported client '{client_id}'; choose from {list(CLIENT_BY_ID)}")
    cpath = spec.config_path(home)
    if not cpath.is_file():
        from .agent_triggers import sync_client_triggers

        cmd, base_args = resolve_wctx_command()
        trig_res = sync_client_triggers(
            spec.id,
            [],
            cmd=cmd,
            base_args=base_args,
            home=home,
            config_dir=config_dir,
        )
        return {
            "client_id": spec.id,
            "client_name": spec.name,
            "path": str(cpath),
            "written": [],
            "removed": [],
            "triggers": trig_res,
        }
    return sync_client_mcp_config(
        client_id,
        [],
        remove_unlisted_wctx=True,
        home=home,
        sync_magpie=False,
        sync_triggers=True,
        config_dir=config_dir,
    )


def render_client_snippet(
    client_id: str,
    desired_servers: list[dict[str, Any]],
) -> str:
    """Render a copy-pasteable configuration snippet for previewing in the Control Console UI."""
    spec = CLIENT_BY_ID.get(client_id)
    if spec is None:
        raise ValueError(f"Unsupported client '{client_id}'")
    cmd, base_args = resolve_wctx_command(sandbox_safe=(spec.id == "agy" and sys.platform == "darwin"))
    kb_user = default_kb_user()

    if spec.format == "dsh-yaml":
        from .agent_triggers import dsh_plugin_path

        return _render_dsh_managed_block(
            desired_servers,
            existing={},
            cmd=cmd,
            base_args=base_args,
            kb_user=kb_user,
            dsh_plugin_file=dsh_plugin_path(),
        )
    if spec.format == "hermes-yaml":
        return _render_hermes_snippet(
            desired_servers,
            cmd=cmd,
            base_args=base_args,
            kb_user=kb_user,
        )
    if spec.format == "codex-toml":
        return "\n\n".join(
            _format_codex_section(s, cmd=cmd, base_args=base_args, kb_user=kb_user).rstrip()
            for s in desired_servers
        )
    root_key = _json_root_key_for_format(spec.format)
    obj = {
        root_key: {
            str(s["server_name"]): _build_json_server_entry(
                spec.id,
                s,
                cmd=cmd,
                base_args=base_args,
                kb_user=kb_user,
                fmt=spec.format,
            )
            for s in desired_servers
            if str(s.get("server_name") or "").strip()
        }
    }
    return json.dumps(obj, ensure_ascii=False, indent=2)


DINGTALK_MCP_SERVER_NAME = "wiki-dingtalk"


def _dsh_info_to_server_spec(name: str, info: dict[str, Any]) -> dict[str, Any] | None:
    mode = str(info.get("mode") or "stdio")
    args = list(info.get("args") or ())
    if mode in {"memory", "hub", "dingtalk"}:
        spec_m: dict[str, Any] = {"server_name": name, "mode": mode}
        cfg_dir = _extract_config_dir_from_args(args)
        if cfg_dir:
            spec_m["config_dir"] = cfg_dir
        if mode == "dingtalk":
            dws_home = _extract_dws_home_from_args(args)
            if dws_home:
                spec_m["dws_home"] = dws_home
        return spec_m
    if mode in {"http", "bridge"} and info.get("url"):
        return {"server_name": name, "mode": mode, "url": str(info["url"])}
    if info.get("vault_path"):
        return {"server_name": name, "mode": "stdio", "vault_path": str(info["vault_path"])}
    return None


def _remove_named_server_from_magpie(home: Path | None, server_name: str) -> bool:
    h = (home or Path.home()).expanduser().resolve()
    magpie_path = h / ".config" / "magpie" / "library.json"
    if not magpie_path.is_file():
        return False
    try:
        old_raw = magpie_path.read_text(encoding="utf-8")
        lib = json.loads(old_raw)
    except (OSError, ValueError):
        return False
    if not isinstance(lib, dict) or not isinstance(lib.get("mcp"), list):
        return False
    changed = False
    new_mcp: list[Any] = []
    for item in lib["mcp"]:
        if isinstance(item, dict) and str(item.get("name") or "").strip() == server_name:
            c_str = str(item.get("command") or "")
            a_lst = [str(x) for x in (item.get("args") or []) if isinstance(x, (str, int, float))]
            u_str = str(item.get("url") or "") or _extract_url_from_args(a_lst)
            hdrs = item.get("headers") if isinstance(item.get("headers"), dict) else None
            if _is_wctx_entry(c_str, a_lst, u_str, hdrs):
                changed = True
                continue
        new_mcp.append(item)
    lib["mcp"] = new_mcp
    applied = lib.get("applied")
    if isinstance(applied, dict):
        for ag_cfg in applied.values():
            if isinstance(ag_cfg, dict) and isinstance(ag_cfg.get("mcp"), list):
                filtered = [x for x in ag_cfg["mcp"] if str(x) != server_name]
                if len(filtered) != len(ag_cfg["mcp"]):
                    ag_cfg["mcp"] = filtered
                    changed = True
    if changed:
        _atomic_write_with_backup(magpie_path, json.dumps(lib, ensure_ascii=False, indent=2) + "\n")
    return changed


def _remove_named_server_from_client(
    spec: ClientSpec,
    server_name: str,
    *,
    home: Path | None = None,
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    cpath = spec.config_path(home)
    if not cpath.is_file():
        return {"client_id": spec.id, "client_name": spec.name, "path": str(cpath), "written": [], "removed": []}
    removed: list[str] = []
    if spec.format == "dsh-yaml":
        from .agent_triggers import dsh_plugin_path

        plugin_file = dsh_plugin_path(config_dir)
        targets = [cpath]
        h = (home or Path.home()).expanduser().resolve()
        web_cpath = h / ".dsh" / "profiles" / "web" / "cordis.patch.yml"
        if web_cpath != cpath and web_cpath.is_file():
            targets.append(web_cpath)
        for tpath in targets:
            existing = _read_dsh_wctx_servers(tpath)
            if server_name not in existing:
                continue
            remaining = [
                item
                for nm, info in existing.items()
                if nm != server_name
                for item in (_dsh_info_to_server_spec(nm, info),)
                if item is not None
            ]
            res = _patch_dsh_yaml(tpath, remaining, remove_unlisted_wctx=True, dsh_plugin_file=plugin_file)
            if tpath == cpath:
                removed = list(res.get("removed") or [])
    elif spec.format == "hermes-yaml":
        raw_text = cpath.read_text(encoding="utf-8")
        lines = raw_text.splitlines()
        located = _locate_hermes_mcp_section(lines)
        if located is not None:
            header_idx, section_end, entry_indent, _ = located
            leading_lines, existing_entries = _split_hermes_server_entries(
                lines[header_idx + 1 : section_end],
                entry_indent,
            )
            rebuilt_lines: list[str] = []
            for nm, entry_lines in existing_entries:
                info = _parse_hermes_server_entry(nm, entry_lines, entry_indent)
                if nm == server_name and info.get("is_wctx"):
                    removed.append(nm)
                    continue
                rebuilt_lines.extend(entry_lines)
            if removed:
                if not rebuilt_lines and not any(ln.strip() for ln in leading_lines):
                    sec_lines = ["mcp_servers: {}"]
                else:
                    sec_lines = ["mcp_servers:", *leading_lines, *rebuilt_lines]
                new_text = "\n".join([*lines[:header_idx], *sec_lines, *lines[section_end:]]).rstrip("\n") + "\n"
                _atomic_write_with_backup(cpath, new_text)
    elif spec.format == "codex-toml":
        existing_wctx = _read_codex_wctx_servers(cpath)
        if server_name in existing_wctx:
            lines = cpath.read_text(encoding="utf-8").splitlines()
            kept_lines: list[str] = []
            skipping = False
            for ln in lines:
                m = _TOML_HEADER_RE.match(ln)
                if m:
                    sec = m.group(1).strip()
                    if sec.startswith("mcp_servers."):
                        head_key = sec[len("mcp_servers."):].strip().split(".", 1)[0].strip('"').strip("'")
                        skipping = head_key == server_name
                    else:
                        skipping = False
                if not skipping:
                    kept_lines.append(ln)
            while kept_lines and not kept_lines[-1].strip():
                kept_lines.pop()
            final_text = ("\n".join(kept_lines) + "\n") if kept_lines else ""
            _atomic_write_with_backup(cpath, final_text)
            removed.append(server_name)
    else:
        root_key = _json_root_key_for_format(spec.format)
        raw = cpath.read_text(encoding="utf-8").strip()
        if raw:
            loaded = _load_json_lenient(raw)
            if isinstance(loaded, dict) and isinstance(loaded.get(root_key), dict):
                mcp_map = loaded[root_key]
                entry = mcp_map.get(server_name)
                if isinstance(entry, dict):
                    c_str, a_lst, u_str, hdrs, _ = _parse_json_mcp_entry(entry, fmt=spec.format)
                    if _is_wctx_entry(c_str, a_lst, u_str, hdrs):
                        mcp_map.pop(server_name, None)
                        removed.append(server_name)
                        _atomic_write_with_backup(cpath, json.dumps(loaded, ensure_ascii=False, indent=2) + "\n")
    return {"client_id": spec.id, "client_name": spec.name, "path": str(cpath), "written": [], "removed": removed}


def sync_dingtalk_mcp_clients(
    config_dir: Path | str,
    *,
    enable: bool = True,
    dws_home: Path | str | None = None,
    home: Path | None = None,
    client_ids: list[str] | tuple[str, ...] | None = None,
    sync_magpie: bool = True,
    server_name: str = DINGTALK_MCP_SERVER_NAME,
) -> list[dict[str, Any]]:
    """Opt-in write or remove the local-only `wiki-dingtalk` MCP entry across detected AI clients.

    Preserves unrelated vault, `wiki-hub`, `wiki-memory`, and third-party MCP entries.
    `--config-dir` always refers to `wctx_config_dir`; `--dws-home` is emitted solely for
    `mode == "dingtalk"` when explicitly provided.
    """
    cfg_dir = str(Path(config_dir).expanduser().resolve())
    sname = str(server_name or DINGTALK_MCP_SERVER_NAME).strip() or DINGTALK_MCP_SERVER_NAME

    if client_ids is not None:
        target_specs: list[ClientSpec] = []
        for cid in client_ids:
            spec = CLIENT_BY_ID.get(str(cid).strip())
            if spec is None:
                raise ValueError(f"Unsupported client '{cid}'; choose from {list(CLIENT_BY_ID)}")
            target_specs.append(spec)
    else:
        target_specs = []
        for info in inspect_all_clients(home=home):
            if info.get("installed") or info.get("config_exists"):
                spec = CLIENT_BY_ID.get(str(info["id"]))
                if spec is not None:
                    target_specs.append(spec)

    results: list[dict[str, Any]] = []
    if enable:
        server_spec: dict[str, Any] = {
            "server_name": sname,
            "mode": "dingtalk",
            "config_dir": cfg_dir,
        }
        if dws_home is not None and str(dws_home).strip():
            server_spec["dws_home"] = str(Path(dws_home).expanduser().resolve())
        for spec in target_specs:
            res = sync_client_mcp_config(
                spec.id,
                [server_spec],
                remove_unlisted_wctx=False,
                home=home,
                sync_magpie=False,
                sync_triggers=False,
                config_dir=cfg_dir,
            )
            results.append(res)
        if sync_magpie and target_specs:
            _sync_magpie_library_if_present(home, [server_spec], remove_unlisted_wctx=False)
    else:
        for spec in target_specs:
            results.append(
                _remove_named_server_from_client(spec, sname, home=home, config_dir=cfg_dir)
            )
        if sync_magpie:
            _remove_named_server_from_magpie(home, sname)
    return results


def remove_vault_from_configured_clients(
    server_name: str,
    *,
    home: Path | None = None,
    config_dir: Path | str | None = None,
    sync_magpie: bool = True,
    sync_triggers: bool = True,
) -> list[dict[str, Any]]:
    """Remove a single vault MCP entry from configured AI clients and refresh their triggers.

    Preserves unrelated vaults, `wiki-kb`, `wiki-memory`, `wiki-dingtalk`, third-party MCP entries,
    and each client's active hub/legacy topology.
    """
    sname = str(server_name or "").strip()
    if not sname:
        return []

    cmd, base_args = resolve_wctx_command()
    results: list[dict[str, Any]] = []
    for info in inspect_all_clients(home=home):
        if not (info.get("installed") or info.get("config_exists")):
            continue
        cfg_srvs = info.get("configured_servers") or {}
        if not isinstance(cfg_srvs, dict) or not cfg_srvs:
            continue
        spec = CLIENT_BY_ID.get(str(info.get("id") or ""))
        if spec is None:
            continue

        res: dict[str, Any] = {
            "client_id": spec.id,
            "client_name": spec.name,
            "path": str(spec.config_path(home)),
            "written": [],
            "removed": [],
        }
        removed_here = False
        if sname in cfg_srvs:
            res = _remove_named_server_from_client(spec, sname, home=home, config_dir=config_dir)
            removed_here = bool(res.get("removed"))

        has_hub = "wiki-kb" in cfg_srvs
        if sync_triggers and (removed_here or has_hub):
            from .agent_triggers import sync_client_triggers

            if has_hub:
                remaining_specs: list[dict[str, Any]] = []
                for nm, sinfo in cfg_srvs.items():
                    if nm == sname:
                        continue
                    if nm == "wiki-kb" or nm == "wiki-memory":
                        converted = _dsh_info_to_server_spec(nm, sinfo) if isinstance(sinfo, dict) else None
                        remaining_specs.append(
                            converted
                            or {
                                "server_name": nm,
                                "mode": "hub" if nm == "wiki-kb" else "memory",
                            }
                        )
                if not any(x.get("server_name") == "wiki-kb" for x in remaining_specs):
                    remaining_specs.insert(0, {"server_name": "wiki-kb", "mode": "hub"})
            else:
                remaining_specs = []
                for nm, sinfo in cfg_srvs.items():
                    if nm == sname:
                        continue
                    if isinstance(sinfo, dict):
                        converted = _dsh_info_to_server_spec(nm, sinfo)
                        if converted is not None:
                            remaining_specs.append(converted)
                            continue
                        mode = str(sinfo.get("mode") or "stdio").strip().lower()
                        remaining_specs.append({"server_name": nm, "mode": mode})
            res["triggers"] = sync_client_triggers(
                spec.id,
                remaining_specs,
                cmd=cmd,
                base_args=base_args,
                home=home,
                config_dir=config_dir,
                prefer_console_catalog=False,
            )
        results.append(res)

    if sync_magpie:
        _remove_named_server_from_magpie(home, sname)
    return results
