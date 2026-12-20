"""Environment diagnostics (`wctx doctor`) and background daemon service helper (`wctx service`).

Zero-dependency operational utilities for first-time setup and production deployment:
- `run_doctor`: checks Python runtime, `wctx` PATH resolution, `poppler` (`pdftotext`/`pdftoppm`),
  multimodal OCR/ASR env hooks, AI client configs, console vault registry, and service status.
- `render_service_definition` / `install_service` / `uninstall_service` / `service_status`:
  generates and manages macOS `launchd` agents or Linux `systemd --user` units for
  `wctx ui` (loopback admin console) and `wctx gateway` (production Bearer-authenticated gateway).
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import ipaddress
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from xml.sax.saxutils import escape as xml_escape

from . import __version__
from .net import describe_trust_store, probe_tls as _tls_handshake
from .clients import inspect_all_clients, resolve_wctx_command
from .state_lock import resolve_external_tool


def _is_loopback_host(host: str) -> bool:
    h = host.strip().lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _resolve_installed_engine_binary(engine_path: Path | str | None = None) -> Path | None:
    if engine_path is not None:
        p = Path(engine_path).expanduser()
        return p.resolve() if p.is_file() else None
    cmd, _ = resolve_wctx_command()
    cand = Path(cmd).expanduser()
    if not cand.is_file():
        return None
    try:
        resolved = cand.resolve()
        # Follow POSIX shell shim (`exec '/Applications/wiki-context.app/.../wctx' "$@"`)
        if resolved.stat().st_size < 4096:
            head = resolved.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r"""exec\s+['"]([^'"]+wctx)['"]""", head)
            if m:
                target = Path(m.group(1)).expanduser()
                if target.is_file():
                    return target.resolve()
        return resolved
    except OSError:
        return None


def detect_stale_mcp_processes(engine_path: Path | str | None = None) -> list[dict[str, Any]]:
    """Detect long-lived `wctx serve` / `wctx memory serve` processes older than the current engine binary."""
    if sys.platform == "win32":
        return []
    bin_path = _resolve_installed_engine_binary(engine_path)
    if bin_path is None:
        return []
    try:
        bin_mtime = float(bin_path.stat().st_mtime)
    except OSError:
        return []
    try:
        res = subprocess.run(
            ["ps", "-eo", "pid=,lstart=,command="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []

    me = os.getpid()
    stale: list[dict[str, Any]] = []
    for raw_ln in res.stdout.splitlines():
        parts = raw_ln.strip().split(None, 6)
        if len(parts) < 7:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid == me:
            continue
        cmd_str = parts[6]
        if not (("wctx" in cmd_str or "wiki_context" in cmd_str) and re.search(r"\b(?:hub\s+|memory\s+)?serve\b", cmd_str)):
            continue
        lstart_str = " ".join(parts[1:6])
        try:
            started_dt = dt.datetime.strptime(lstart_str, "%a %b %d %H:%M:%S %Y")
            started_ts = started_dt.timestamp()
        except ValueError:
            continue
        if started_ts < (bin_mtime - 5.0):
            stale.append({
                "pid": pid,
                "started_at": started_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "command": cmd_str[:180],
            })
    return stale


def _probe_tcp(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _poppler_install_hint() -> str:
    if sys.platform == "darwin":
        return "brew install poppler"
    if sys.platform.startswith("linux"):
        return "sudo apt-get update && sudo apt-get install -y poppler-utils"
    return "Install poppler (provides pdftotext & pdftoppm) and add it to PATH"


def _soffice_install_hint() -> str:
    if sys.platform == "darwin":
        return "brew install --cask libreoffice"
    if sys.platform.startswith("linux"):
        return "sudo apt-get update && sudo apt-get install -y libreoffice"
    return "Install LibreOffice (provides soffice) for Office visual page preview"


def _detect_optional_office_packages() -> dict[str, bool]:
    return {
        "python-docx": importlib.util.find_spec("docx") is not None,
        "openpyxl": importlib.util.find_spec("openpyxl") is not None,
        "python-pptx": importlib.util.find_spec("pptx") is not None,
    }


def _tls_check_detail(tls_info: dict[str, Any], probe: dict[str, Any] | None) -> str:
    """One-line summary of the resolved CA bundle, optionally with a live handshake."""
    if not tls_info.get("ok"):
        return str(tls_info.get("error") or "未找到可用的根证书，任何 HTTPS 请求都会失败")
    detail = (
        f"来源 {tls_info.get('source')} · {tls_info.get('cafile') or '系统证书库'}"
        f"（{tls_info.get('ca_count')} 个根证书）"
    )
    if probe:
        host = probe.get("host") or "目标站点"
        if probe.get("ok"):
            detail += f" · 实测握手 {host} 成功"
        else:
            detail += f" · 实测握手 {host} 失败：{probe.get('error') or '未知错误'}"
    return detail


def _probe_configured_llm_tls(cfg_dir: Path) -> dict[str, Any]:
    """Handshake-test the host of the configured LLM endpoint (no request, no token spend)."""
    host = "api.deepseek.com"
    try:
        raw = json.loads((cfg_dir / "console.json").read_text(encoding="utf-8"))
        compiler = raw.get("llm_compiler") if isinstance(raw, dict) else None
        base_url = str((compiler or {}).get("base_url") or "").strip()
        parsed = urlparse(base_url)
        if parsed.hostname:
            host = parsed.hostname
    except (OSError, ValueError, AttributeError):
        pass
    return _tls_handshake(host)



def _resolve_config_dir(config_dir: Path | str | None = None) -> Path:
    base = config_dir or os.environ.get("WCTX_HOME") or (Path.home() / ".wiki-context")
    return Path(base).expanduser().resolve()


def _service_metadata(target: str, *, platform: str | None = None, home: Path | None = None) -> dict[str, Any]:
    if target not in {"ui", "gateway"}:
        raise ValueError(f"Unsupported service target '{target}' (expected 'ui' or 'gateway')")
    plat = platform or sys.platform
    user_home = (home or Path.home()).expanduser().resolve()
    if plat == "darwin":
        label = f"io.wikicontext.{target}"
        return {
            "platform": "launchd",
            "label": label,
            "service_path": user_home / "Library" / "LaunchAgents" / f"{label}.plist",
            "log_path": user_home / ".wiki-context" / f"{target}.log",
        }
    if plat.startswith("linux"):
        label = f"wctx-{target}.service"
        return {
            "platform": "systemd",
            "label": label,
            "service_path": user_home / ".config" / "systemd" / "user" / label,
            "log_path": user_home / ".wiki-context" / f"{target}.log",
        }
    return {
        "platform": "unsupported",
        "label": f"wctx-{target}",
        "service_path": user_home / ".wiki-context" / f"{target}.service",
        "log_path": user_home / ".wiki-context" / f"{target}.log",
    }


def service_status(
    target: str,
    *,
    platform: str | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Inspect user-level daemon installation & runtime state for `ui` or `gateway`."""
    meta = _service_metadata(target, platform=platform, home=home)
    spath: Path = meta["service_path"]
    installed = spath.is_file()
    running = False
    detail = "not installed"

    if installed:
        detail = "installed"
        if meta["platform"] == "launchd":
            res = subprocess.run(
                ["launchctl", "list", meta["label"]],
                capture_output=True,
                text=True,
                check=False,
            )
            running = res.returncode == 0
            detail = "loaded (launchd)" if running else "installed (not loaded)"
        elif meta["platform"] == "systemd":
            res = subprocess.run(
                ["systemctl", "--user", "is-active", meta["label"]],
                capture_output=True,
                text=True,
                check=False,
            )
            running = res.returncode == 0 and res.stdout.strip() == "active"
            detail = res.stdout.strip() or ("active" if running else "inactive")

    return {
        "target": target,
        "platform": meta["platform"],
        "label": meta["label"],
        "service_path": str(spath),
        "log_path": str(meta["log_path"]),
        "installed": installed,
        "running": running,
        "detail": detail,
    }


def render_service_definition(
    target: str,
    *,
    host: str = "127.0.0.1",
    port: int | None = None,
    config_dir: Path | str | None = None,
    vault_specs: list[str] | None = None,
    token_file: Path | str | None = None,
    allow_remote_admin: bool = False,
    platform: str | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Build a macOS `launchd` plist or Linux `systemd --user` service unit for `ui` or `gateway`."""
    meta = _service_metadata(target, platform=platform, home=home)
    if meta["platform"] == "unsupported":
        raise RuntimeError(f"Background service generation is only supported on macOS (launchd) and Linux (systemd), got '{sys.platform}'")

    chosen_port = int(port if port is not None else (8765 if target == "ui" else 8090))
    if target == "ui" and not allow_remote_admin and not _is_loopback_host(host):
        raise ValueError(
            f"Refusing to configure background Control Console (`ui`) on non-loopback host '{host}' "
            "without --allow-remote-admin. Use `--target gateway` for team network serving."
        )

    cmd, base_args = resolve_wctx_command()
    argv: list[str] = [cmd, *base_args, target, "--host", host, "--port", str(chosen_port)]
    cfg_dir = _resolve_config_dir(config_dir)

    if target == "ui":
        argv.append("--no-browser")
        argv.extend(["--config-dir", str(cfg_dir)])
        for v in vault_specs or []:
            argv.extend(["--vault", v])
        if allow_remote_admin:
            argv.append("--allow-remote-admin")
    else:
        for v in vault_specs or []:
            argv.extend(["--vault", v])
        if not vault_specs:
            argv.extend(["--config-dir", str(cfg_dir)])
        tok_path = Path(token_file).expanduser().resolve() if token_file else (cfg_dir / "tokens.json")
        argv.extend(["--token-file", str(tok_path)])

    log_path = str(meta["log_path"])
    path_env = os.environ.get("PATH") or "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

    if meta["platform"] == "launchd":
        prog_args = "\n".join(f"    <string>{xml_escape(a)}</string>" for a in argv)
        content = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0">\n'
            "<dict>\n"
            "  <key>Label</key>\n"
            f"  <string>{xml_escape(meta['label'])}</string>\n"
            "  <key>ProgramArguments</key>\n"
            "  <array>\n"
            f"{prog_args}\n"
            "  </array>\n"
            "  <key>EnvironmentVariables</key>\n"
            "  <dict>\n"
            "    <key>PATH</key>\n"
            f"    <string>{xml_escape(path_env)}</string>\n"
            "  </dict>\n"
            "  <key>RunAtLoad</key>\n"
            "  <true/>\n"
            "  <key>KeepAlive</key>\n"
            "  <true/>\n"
            "  <key>StandardOutPath</key>\n"
            f"  <string>{xml_escape(log_path)}</string>\n"
            "  <key>StandardErrorPath</key>\n"
            f"  <string>{xml_escape(log_path)}</string>\n"
            "</dict>\n"
            "</plist>\n"
        )
    else:
        exec_line = " ".join(shlex.quote(a) for a in argv)
        content = (
            "[Unit]\n"
            f"Description=wiki-context ({target})\n"
            "After=network.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            f"ExecStart={exec_line}\n"
            "Restart=on-failure\n"
            "RestartSec=3\n"
            f"Environment=PATH={path_env}\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )

    return {
        "target": target,
        "platform": meta["platform"],
        "label": meta["label"],
        "service_path": str(meta["service_path"]),
        "log_path": log_path,
        "command": " ".join(shlex.quote(a) for a in argv),
        "content": content,
    }


def install_service(
    target: str,
    *,
    host: str = "127.0.0.1",
    port: int | None = None,
    config_dir: Path | str | None = None,
    vault_specs: list[str] | None = None,
    token_file: Path | str | None = None,
    allow_remote_admin: bool = False,
    dry_run: bool = False,
    activate: bool = True,
    platform: str | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Write user-level daemon service file and optionally enable/start it."""
    spec = render_service_definition(
        target,
        host=host,
        port=port,
        config_dir=config_dir,
        vault_specs=vault_specs,
        token_file=token_file,
        allow_remote_admin=allow_remote_admin,
        platform=platform,
        home=home,
    )
    if dry_run:
        return {**spec, "dry_run": True, "installed": False, "activated": False}

    spath = Path(spec["service_path"])
    spath.parent.mkdir(parents=True, exist_ok=True)
    Path(spec["log_path"]).parent.mkdir(parents=True, exist_ok=True)
    spath.write_text(spec["content"], encoding="utf-8")

    activated = False
    activation_msg = "written (not activated)"
    if activate:
        if spec["platform"] == "launchd":
            subprocess.run(["launchctl", "unload", str(spath)], capture_output=True, text=True, check=False)
            res = subprocess.run(["launchctl", "load", "-w", str(spath)], capture_output=True, text=True, check=False)
            activated = res.returncode == 0
            activation_msg = "launchctl load -w ok" if activated else (res.stderr.strip() or res.stdout.strip() or "launchctl failed")
        elif spec["platform"] == "systemd":
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, text=True, check=False)
            res = subprocess.run(
                ["systemctl", "--user", "enable", "--now", spec["label"]],
                capture_output=True,
                text=True,
                check=False,
            )
            activated = res.returncode == 0
            activation_msg = "systemctl enable --now ok" if activated else (res.stderr.strip() or res.stdout.strip() or "systemctl failed")

    return {
        **spec,
        "dry_run": False,
        "installed": True,
        "activated": activated,
        "activation_detail": activation_msg,
    }


def uninstall_service(
    target: str,
    *,
    dry_run: bool = False,
    activate: bool = True,
    platform: str | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Unload and remove a user-level daemon service file."""
    meta = _service_metadata(target, platform=platform, home=home)
    spath: Path = meta["service_path"]
    existed = spath.is_file()
    if dry_run:
        return {
            "target": target,
            "platform": meta["platform"],
            "service_path": str(spath),
            "existed": existed,
            "removed": False,
            "dry_run": True,
        }

    if activate and existed:
        if meta["platform"] == "launchd":
            subprocess.run(["launchctl", "unload", "-w", str(spath)], capture_output=True, text=True, check=False)
        elif meta["platform"] == "systemd":
            subprocess.run(["systemctl", "--user", "disable", "--now", meta["label"]], capture_output=True, text=True, check=False)
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, text=True, check=False)

    if existed:
        spath.unlink(missing_ok=True)
    return {
        "target": target,
        "platform": meta["platform"],
        "service_path": str(spath),
        "existed": existed,
        "removed": existed,
        "dry_run": False,
    }


def run_doctor(
    *,
    config_dir: Path | str | None = None,
    client_home: Path | None = None,
    ui_port: int = 8765,
    gateway_port: int = 8090,
    probe_tls: bool = False,
) -> dict[str, Any]:
    """Run a comprehensive first-time installation & runtime health diagnostic."""
    cfg_dir = _resolve_config_dir(config_dir)
    console_file = cfg_dir / "console.json"
    tokens_file = cfg_dir / "tokens.json"

    vault_count = 0
    cdata: dict[str, Any] = {}
    if console_file.is_file():
        try:
            loaded_c = json.loads(console_file.read_text(encoding="utf-8"))
            if isinstance(loaded_c, dict):
                cdata = loaded_c
                vault_count = len(
                    [
                        v
                        for v in (cdata.get("vaults") or [])
                        if isinstance(v, dict) and (v.get("path") or v.get("gateway_url"))
                    ]
                )
        except (OSError, ValueError):
            pass

    active_token_count = 0
    if tokens_file.is_file():
        try:
            tdata = json.loads(tokens_file.read_text(encoding="utf-8"))
            toks = tdata.get("tokens") if isinstance(tdata, dict) else []
            active_token_count = len([t for t in (toks or []) if isinstance(t, dict) and not t.get("disabled")])
        except (OSError, ValueError):
            pass

    cmd, base_args = resolve_wctx_command()
    wctx_in_path = shutil.which("wctx") or (cmd if Path(cmd).name.startswith("wctx") else None)
    pdftotext_path = resolve_external_tool("pdftotext")
    pdftoppm_path = resolve_external_tool("pdftoppm")
    soffice_path = resolve_external_tool("soffice")
    tailscale_path = resolve_external_tool("tailscale")
    office_packages = _detect_optional_office_packages()
    office_all_installed = all(office_packages.values())
    office_installed_list = [k for k, v in office_packages.items() if v]
    llm_compiler_cfg = cdata.get("llm_compiler") if isinstance(cdata.get("llm_compiler"), dict) else {}
    console_ocr_cmd = str(llm_compiler_cfg.get("ocr_cmd") or "").strip()
    console_asr_cmd = str(llm_compiler_cfg.get("asr_cmd") or "").strip()
    ocr_cmd = (os.environ.get("WCTX_OCR_CMD") or console_ocr_cmd or "").strip()
    asr_cmd = (os.environ.get("WCTX_ASR_CMD") or console_asr_cmd or "").strip()
    vlm_key_set = bool((os.environ.get("WCTX_VLM_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip())

    tls_info = describe_trust_store()
    tls_probe: dict[str, Any] | None = None
    if probe_tls:
        tls_probe = _probe_configured_llm_tls(cfg_dir)

    clients = inspect_all_clients(home=client_home)
    installed_clients = [c for c in clients if c.get("installed")]
    configured_clients = [c for c in installed_clients if c.get("configured_servers")]
    stale_mcp = detect_stale_mcp_processes()

    min_py = (3, 11)
    min_py_str = f"{min_py[0]}.{min_py[1]}"
    py_ok = sys.version_info >= min_py
    poppler_hint = _poppler_install_hint()
    soffice_hint = _soffice_install_hint()
    checks: list[dict[str, Any]] = [
        {
            "id": "python",
            "label": f"Python 运行环境 (>= {min_py_str})",
            "ok": py_ok,
            "level": "ok" if py_ok else "error",
            "detail": f"Python {sys.version.split()[0]} ({sys.executable})",
            "fix": "" if py_ok else f"请升级至 Python {min_py_str}+",
        },
        {
            "id": "tls_trust_store",
            "label": "HTTPS 根证书信任库",
            "ok": bool(tls_info.get("ok")),
            "level": "ok" if tls_info.get("ok") else "error",
            "detail": _tls_check_detail(tls_info, tls_probe),
            "fix": "" if tls_info.get("ok") else "设置 WCTX_CA_BUNDLE=/etc/ssl/cert.pem 或安装 certifi，然后重启 wiki-context",
        },
        {
            "id": "wctx_path",
            "label": "wctx 全局命令行入口",
            "ok": bool(wctx_in_path),
            "level": "ok" if wctx_in_path else "warn",
            "detail": wctx_in_path or f"未在 PATH 中找到 wctx（当前回退为 {' '.join([cmd, *base_args])}）",
            "fix": "" if wctx_in_path else "pipx install git+https://github.com/Minokun/wiki-context.git",
        },
        {
            "id": "pdftotext",
            "label": "PDF 文本提取器 (pdftotext)",
            "ok": bool(pdftotext_path),
            "level": "ok" if pdftotext_path else "warn",
            "detail": pdftotext_path or "未检测到 pdftotext（PDF 资料将无法提取正文文本）",
            "fix": "" if pdftotext_path else poppler_hint,
        },
        {
            "id": "pdftoppm",
            "label": "PDF 多模态视觉渲染 (pdftoppm)",
            "ok": bool(pdftoppm_path),
            "level": "ok" if pdftoppm_path else "info",
            "detail": pdftoppm_path or "未检测到 pdftoppm（wiki_inspect_visual 将无法渲染 PDF 整页图片）",
            "fix": "" if pdftoppm_path else poppler_hint,
        },
        {
            "id": "soffice",
            "label": "Office 视觉渲染引擎 (soffice)",
            "ok": bool(soffice_path),
            "level": "ok" if soffice_path else "info",
            "detail": soffice_path or "未检测到 soffice（Office 预览将自动降级为结构化 JSON / 表格预览）",
            "fix": "" if soffice_path else soffice_hint,
        },
        {
            "id": "office_optional",
            "label": "可选 Office 增强套件 ([office])",
            "ok": office_all_installed,
            "level": "ok" if office_all_installed else "info",
            "detail": (
                "已完整安装 python-docx / openpyxl / python-pptx"
                if office_all_installed
                else (
                    f"部分安装 ({', '.join(office_installed_list)})，其余走纯 stdlib OOXML 引擎"
                    if office_installed_list
                    else "未安装（默认启用零依赖纯 stdlib OOXML 生成与局部 Patch 引擎）"
                )
            ),
            "fix": "" if office_all_installed else "pip install 'wiki-context[office]'  # 可选增强，非必需",
        },
        {
            "id": "vaults",
            "label": "已纳管知识库数量",
            "ok": vault_count > 0,
            "level": "ok" if vault_count > 0 else "info",
            "detail": f"已纳管 {vault_count} 个知识库（配置目录: {cfg_dir}）",
            "fix": "" if vault_count > 0 else "wctx ui  # 在 Web 控制中心选择文件夹完成初始化",
        },
        {
            "id": "clients",
            "label": "本机 AI 客户端 MCP 挂载",
            "ok": bool(configured_clients) or not installed_clients,
            "level": "ok" if configured_clients else ("warn" if installed_clients else "info"),
            "detail": (
                f"检测到 {len(installed_clients)} 个已安装客户端，其中 {len(configured_clients)} 个已配置 wiki-context"
                if installed_clients
                else "未检测到 DSH / Codex / Claude Code / WorkBuddy / Cursor / Antigravity"
            ),
            "fix": "" if configured_clients or not installed_clients else "在 wctx ui ->「MCP 客户端配置」点击一键同步",
        },
        {
            "id": "mcp_processes",
            "label": "常驻 MCP 进程版本状态",
            "ok": not stale_mcp,
            "level": "ok" if not stale_mcp else "warn",
            "detail": (
                f"检测到 {len(stale_mcp)} 个升级前启动的常驻 MCP 进程仍在运行旧版引擎"
                if stale_mcp
                else "未发现运行旧版引擎的常驻 MCP 进程"
            ),
            "fix": "" if not stale_mcp else "在控制中心「网络与客户端」点击「一键重载客户端 MCP」，或执行 wctx memory sync-clients",
        },
    ]

    return {
        "version": __version__,
        "platform": sys.platform,
        "python": {"version": sys.version.split()[0], "executable": sys.executable, "ok": py_ok},
        "wctx_cli": {"command": cmd, "base_args": base_args, "in_path": bool(wctx_in_path), "which": wctx_in_path or ""},
        "tls": {**tls_info, "probe": tls_probe},
        "tools": {
            "pdftotext": {"available": bool(pdftotext_path), "path": pdftotext_path or "", "install_hint": poppler_hint},
            "pdftoppm": {"available": bool(pdftoppm_path), "path": pdftoppm_path or "", "install_hint": poppler_hint},
            "soffice": {"available": bool(soffice_path), "path": soffice_path or "", "install_hint": soffice_hint},
            "office": {"available": office_all_installed, "packages": office_packages},
            "tailscale": {"available": bool(tailscale_path), "path": tailscale_path or ""},
            "ocr_cmd_configured": bool(ocr_cmd),
            "asr_cmd_configured": bool(asr_cmd),
            "vlm_key_configured": vlm_key_set,
        },
        "console": {
            "config_dir": str(cfg_dir),
            "console_file_exists": console_file.is_file(),
            "tokens_file_exists": tokens_file.is_file(),
            "vault_count": vault_count,
            "active_token_count": active_token_count,
        },
        "ports": {
            "ui_port": ui_port,
            "ui_listening": _probe_tcp("127.0.0.1", ui_port),
            "gateway_port": gateway_port,
            "gateway_listening": _probe_tcp("127.0.0.1", gateway_port),
        },
        "services": {
            "ui": service_status("ui", home=client_home),
            "gateway": service_status("gateway", home=client_home),
        },
        "clients_summary": [
            {
                "id": c["id"],
                "name": c["name"],
                "installed": c["installed"],
                "configured_count": len(c.get("configured_servers") or {}),
            }
            for c in clients
        ],
        "checks": checks,
        "security_boundary": {
            "ui": "wctx ui 默认仅绑定 127.0.0.1（无密码本机管理面板 + 开发网关，CSRF 保护）",
            "gateway": "wctx gateway 面向团队多人共享部署（强制 SHA-256 Bearer Token 鉴权，无管理接口）",
        },
    }
