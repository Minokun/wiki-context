"""Incremental source-to-mirror synchronization with multimodal visual assets, VLM, OCR & ASR hooks.

Scans ``<vault>/<sources_dir>/`` read-only, computes SHA-256 digests, extracts:
- Structured documents via ``extract_document`` + embedded diagrams into ``mirrors/.assets/``
- Sparse PDF ``visual_pages`` rendered selectively via ``pdftoppm`` (when installed)
- Optional zero-SDK ``HttpVLMProvider`` (`WCTX_VLM_MODEL`) or ``CommandOCRProvider`` (`WCTX_OCR_CMD`)
  captioning only visual assets / scanned pages
- Optional ``WCTX_ASR_CMD`` hook transcribing audio/video recordings with timestamp locators
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Protocol

from .compiler import LLM_PROVIDER_PRESETS, is_local_llm_url
from .config import VaultConfig
from .net import is_private_or_local_llm_url, resolve_llm_api_key, ssl_context, validate_llm_base_url
from .search import is_excluded_source, load_exclude_patterns
from .state_lock import atomic_write_text, file_lock, resolve_external_tool
from .time_utils import SHANGHAI_TZ, iso_shanghai, parse_iso_epoch, to_shanghai_iso
from .extract import (
    ExtractedDocument,
    _extract_transcript,
    _mime_for_ext,
    extract_archive_assets,
    extract_document,
    supports_native,
)
from .policy import (
    AUDIO_VIDEO_EXTS,
    IMAGE_EXTS,
    LEGACY_OFFICE_EXTS,
    SKIP_DIR_NAMES,
    source_skip_reason,
)


def _extract_upstream_source_meta(source_path: Path) -> tuple[str, str]:
    """Read optional `source_mtime` and `source_author` from Markdown frontmatter, falling back to file mtime."""
    src_mtime = ""
    src_author = ""
    if source_path.suffix.lower() in {".md", ".markdown"}:
        try:
            head = source_path.read_text(encoding="utf-8", errors="replace")[:8192]
        except OSError:
            head = ""
        if head.startswith("---\n") or head.startswith("---\r\n"):
            lines = head.splitlines()
            fm_lines: list[str] = []
            for idx in range(1, len(lines)):
                if lines[idx].strip() == "---":
                    fm_lines = lines[1:idx]
                    break
            kv: dict[str, str] = {}
            for ln in fm_lines:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    val = v.strip().strip('"').strip("'")
                    if val:
                        kv[k.strip().lower()] = val
            raw_mt = kv.get("source_mtime") or kv.get("svn_mtime") or kv.get("modified_at") or kv.get("updated_at") or ""
            if raw_mt:
                src_mtime = to_shanghai_iso(raw_mt)
            src_author = (
                kv.get("source_author") or kv.get("svn_author") or kv.get("author") or kv.get("uploader") or ""
            ).strip()
    if not src_mtime:
        try:
            src_mtime = iso_shanghai(dt.datetime.fromtimestamp(source_path.stat().st_mtime, tz=SHANGHAI_TZ))
        except OSError:
            src_mtime = ""
    return src_mtime, src_author


class OCRProvider(Protocol):
    def extract(self, source_path: Path) -> ExtractedDocument: ...


def _split_command_template(template: str, *, is_windows: bool | None = None) -> list[str]:
    """Split a CLI command template without stripping Windows path backslashes."""
    win = (os.name == "nt") if is_windows is None else bool(is_windows)
    if not win:
        return shlex.split(template, posix=True)
    tokens: list[str] = []
    for tok in shlex.split(template, posix=False):
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in {'"', "'"}:
            quote = tok[0]
            inner = tok[1:-1]
            inner = inner.replace('\\"', '"') if quote == '"' else inner.replace("\\'", "'")
            tokens.append(inner)
        else:
            tokens.append(tok)
    return tokens


class CommandOCRProvider:
    """Runs an external CLI OCR or ASR command template (`{input}`, optional `{output}`)."""

    def __init__(self, command_template: str, *, timeout_sec: int = 600, method_name: str = "cmd-ocr"):
        self.command_template = command_template.strip()
        self.timeout_sec = timeout_sec
        self.method_name = method_name

    def extract(self, source_path: Path) -> ExtractedDocument:
        with tempfile.TemporaryDirectory(prefix="wctx-ext-") as td:
            out_md = Path(td) / "out.md"
            uses_out_file = "{output}" in self.command_template
            argv = [
                part.replace("{input}", str(source_path)).replace("{output}", str(out_md))
                for part in _split_command_template(self.command_template)
            ]
            try:
                proc = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.timeout_sec,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                return ExtractedDocument(self.method_name, "", [], 0, [f"External command failed: {exc}"], usable=False)

            if proc.returncode != 0:
                return ExtractedDocument(
                    self.method_name,
                    "",
                    [],
                    0,
                    [f"Command exited {proc.returncode}: {proc.stderr.strip()[:240]}"],
                    usable=False,
                )
            text = out_md.read_text(encoding="utf-8", errors="replace") if (uses_out_file and out_md.is_file()) else proc.stdout
            text = (text or "").strip()
            if not text:
                return ExtractedDocument(self.method_name, "", [], 0, ["Command produced empty output"], usable=False)

            # If ASR returned SRT/VTT cues, structure into timestamped sections automatically
            if "-->" in text and self.method_name == "cmd-asr":
                tmp_vtt = Path(td) / f"{source_path.stem}.vtt"
                tmp_vtt.write_text(text, encoding="utf-8")
                parsed = _extract_transcript(tmp_vtt)
                parsed.method = "cmd-asr"
                return parsed

            return ExtractedDocument(
                method=self.method_name,
                markdown=text + "\n",
                pages=[{"page_num": 0, "page_label": "Extracted", "blocks": [{"type": "Text", "content": text, "format": "text"}]}],
                page_count=1,
                text_char_count=len(text),
                usable=True,
            )


def resolve_asr_cmd_from_console_config(config_dir: Path | str) -> str:
    """Resolve optional ASR command template from ``~/.wiki-context/console.json``."""
    console_p = Path(config_dir).expanduser().resolve() / "console.json"
    if not console_p.is_file():
        return ""
    try:
        loaded = json.loads(console_p.read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and isinstance(loaded.get("llm_compiler"), dict):
            return str(loaded["llm_compiler"].get("asr_cmd") or "").strip()
    except (OSError, ValueError):
        pass
    return ""


class HttpVLMProvider:
    """Zero-SDK OpenAI / Anthropic Vision captioner (`WCTX_VLM_MODEL` or console config)."""

    def __init__(
        self,
        *,
        model: str,
        api_key: str = "",
        base_url: str = "https://api.openai.com/v1",
        protocol: str = "openai",
        timeout_sec: int = 90,
    ):
        self.model = model
        self.api_key = (api_key or "").strip()
        self.base_url = validate_llm_base_url(base_url)
        proto = (protocol or "openai").strip().lower()
        self.protocol = proto if proto in {"openai", "anthropic"} else "openai"
        self.timeout_sec = timeout_sec

    @classmethod
    def from_env(cls) -> HttpVLMProvider | None:
        model = os.environ.get("WCTX_VLM_MODEL", "").strip()
        if not model:
            return None
        proto = (os.environ.get("WCTX_VLM_PROTOCOL") or "openai").strip().lower()
        default_base = "https://api.anthropic.com/v1" if proto == "anthropic" else "https://api.openai.com/v1"
        raw_base_url = (
            os.environ.get("WCTX_VLM_BASE_URL")
            or os.environ.get("WCTX_BASE_URL")
            or default_base
        ).strip()
        try:
            base_url = validate_llm_base_url(raw_base_url)
        except ValueError:
            return None
        key = resolve_llm_api_key(base_url, protocol=proto, vlm=True)
        if not key and not is_private_or_local_llm_url(base_url):
            return None
        return cls(model=model, api_key=key, base_url=base_url, protocol=proto)

    @classmethod
    def resolve_from_console_config(cls, config_dir: Path | str) -> tuple[HttpVLMProvider | None, str]:
        """Resolve optional Vision (VLM) provider & OCR command from `~/.wiki-context/console.json`."""
        base = Path(config_dir).expanduser().resolve()
        console_p = base / "console.json"
        secret_p = base / "llm_secret.json"

        cfg: dict = {}
        if console_p.is_file():
            try:
                loaded = json.loads(console_p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("llm_compiler"), dict):
                    cfg = loaded["llm_compiler"]
            except (OSError, ValueError):
                cfg = {}

        saved_main_key = ""
        saved_vlm_key = ""
        if secret_p.is_file():
            try:
                sec = json.loads(secret_p.read_text(encoding="utf-8"))
                if isinstance(sec, dict):
                    saved_main_key = str(sec.get("api_key") or "").strip()
                    saved_vlm_key = str(sec.get("vlm_api_key") or "").strip()
            except (OSError, ValueError):
                pass

        ocr_cmd = str(cfg.get("ocr_cmd") or "").strip()
        preset_map = {p["id"]: p for p in LLM_PROVIDER_PRESETS}
        provider_id = str(cfg.get("provider") or "deepseek").strip().lower()
        preset = preset_map.get(provider_id) or preset_map["custom"]
        main_proto = str(cfg.get("protocol") or preset["protocol"] or "openai").strip().lower()
        main_base = str(cfg.get("base_url") or preset["base_url"] or "").strip().rstrip("/")
        main_model = str(cfg.get("model") or preset["model"] or "").strip()
        main_key = saved_main_key or (resolve_llm_api_key(main_base, protocol=main_proto) if main_base else "")

        supports_vision = bool(cfg.get("supports_vision", False))
        if supports_vision:
            eff_proto = main_proto
            eff_base = main_base
            eff_model = main_model
            eff_key = main_key
        else:
            eff_model = str(cfg.get("vlm_model") or "").strip()
            if not eff_model:
                return None, ocr_cmd
            eff_proto = str(cfg.get("vlm_protocol") or "openai").strip().lower()
            vlm_base_raw = str(cfg.get("vlm_base_url") or "").strip().rstrip("/")
            eff_base = vlm_base_raw or main_base
            if not eff_base:
                return None, ocr_cmd
            same_endpoint = (not vlm_base_raw) or (vlm_base_raw == main_base)
            env_vlm_key = resolve_llm_api_key(eff_base, protocol=eff_proto, vlm=True)
            eff_key = saved_vlm_key or env_vlm_key or (main_key if same_endpoint else "")

        if not eff_base or not eff_model:
            return None, ocr_cmd
        try:
            validated_base = validate_llm_base_url(eff_base)
        except ValueError:
            return None, ocr_cmd
        if not eff_key and not is_private_or_local_llm_url(validated_base):
            return None, ocr_cmd
        return cls(model=eff_model, api_key=eff_key, base_url=validated_base, protocol=eff_proto), ocr_cmd

    def caption_image(self, image_path: Path) -> str:
        raw = image_path.read_bytes()
        if len(raw) > 8 * 1024 * 1024:
            return ""
        mime = _mime_for_ext(image_path.suffix)
        b64 = base64.b64encode(raw).decode("ascii")
        prompt = (
            "Transcribe all visible text, numbers, table cells, component names, and flowchart arrows "
            "from this technical figure or scanned page accurately into concise Markdown."
        )
        if self.protocol == "anthropic":
            endpoint = validate_llm_base_url(f"{self.base_url}/messages")
            payload = json.dumps({
                "model": self.model,
                "max_tokens": 1500,
                "temperature": 0.0,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image",
                                "source": {"type": "base64", "media_type": mime, "data": b64},
                            },
                            {"type": "text", "text": prompt},
                        ],
                    }
                ],
            }).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "anthropic-version": "2023-06-01",
            }
            if self.api_key:
                headers["x-api-key"] = self.api_key
        else:
            endpoint = validate_llm_base_url(f"{self.base_url}/chat/completions")
            payload = json.dumps({
                "model": self.model,
                "temperature": 0.0,
                "max_tokens": 1500,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                        ],
                    }
                ],
            }).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"

        req = urllib.request.Request(
            endpoint,
            data=payload,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec, context=ssl_context()) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            if self.protocol == "anthropic":
                blocks = body.get("content") or []
                txt = "\n".join(
                    str(b.get("text") or "")
                    for b in blocks
                    if isinstance(b, dict) and b.get("type") == "text"
                ).strip()
                return txt
            choices = body.get("choices") or []
            if choices:
                return str((choices[0].get("message") or {}).get("content") or "").strip()
        except Exception:
            return ""
        return ""


def _render_pdf_visual_pages(pdf_path: Path, asset_dir: Path, visual_pages: list[int], *, max_pages: int = 12) -> list[dict]:
    pdftoppm = resolve_external_tool("pdftoppm")
    if not pdftoppm or not visual_pages:
        return []
    rendered: list[dict] = []
    asset_dir.mkdir(parents=True, exist_ok=True)
    for pno in visual_pages[:max_pages]:
        out_stem = asset_dir / f"page-{pno:03d}"
        try:
            proc = subprocess.run(
                [pdftoppm, "-png", "-r", "144", "-singlefile", "-f", str(pno), "-l", str(pno), str(pdf_path), str(out_stem)],
                capture_output=True,
                timeout=30,
                check=False,
            )
            png_file = asset_dir / f"page-{pno:03d}.png"
            if proc.returncode == 0 and png_file.is_file():
                rendered.append({
                    "asset_id": png_file.name,
                    "name": png_file.name,
                    "page_num": pno - 1,
                    "bytes": png_file.stat().st_size,
                    "mime": "image/png",
                })
        except (OSError, subprocess.TimeoutExpired):
            continue
    return rendered


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write(path: Path, content: str) -> None:
    atomic_write_text(path, content)


def _write_text_if_changed(path: Path, content: str) -> bool:
    """Write ``content`` atomically only when on-disk UTF-8 bytes actually differ."""
    encoded = content.encode("utf-8")
    if path.is_file():
        try:
            if path.read_bytes() == encoded:
                return False
        except OSError:
            pass
    _atomic_write(path, content)
    return True


def _owner_mount_for_rel(rel: str, mount_names: list[str]) -> str:
    for mname in mount_names:
        if rel.startswith(f"{mname}/"):
            return mname
    return ""


def _needs_legacy_embedded_asset_backfill(cfg: VaultConfig, rel: str, ext: str) -> bool:
    """Detect legacy DOCX/PPTX mirrors that reported embedded images before `.assets/` extraction existed."""
    if ext.lower() not in {".docx", ".pptx"}:
        return False
    asset_dir = cfg.mirrors_root / ".assets" / rel
    if asset_dir.is_dir():
        try:
            if any(asset_dir.iterdir()):
                return False
        except OSError:
            return False
    sidecar_file = cfg.mirrors_root / f"{rel}.json"
    if not sidecar_file.is_file():
        return False
    try:
        sc = json.loads(sidecar_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(sc, dict) or sc.get("assets"):
        return False
    meta = sc.get("metadata") if isinstance(sc.get("metadata"), dict) else {}
    try:
        if int(meta.get("images") or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    warnings = sc.get("warnings") if isinstance(sc.get("warnings"), list) else []
    return any("图片" in str(w) or "embedded images" in str(w).lower() for w in warnings)


def _guarded_empty_roots(
    cfg: VaultConfig,
    online_roots: set[str],
    root_candidate_counts: dict[str, int],
    root_manifest_counts: dict[str, int],
) -> set[str]:
    guarded: set[str] = set()
    for owner_mount in online_roots:
        is_external = (owner_mount != "") or (cfg.sources_path is not None)
        if not is_external:
            continue
        if root_candidate_counts.get(owner_mount, 0) == 0 and root_manifest_counts.get(owner_mount, 0) >= 5:
            guarded.add(owner_mount)
    return guarded


def _resolve_mirror_candidate(cfg: VaultConfig, raw_path: Any) -> Path | None:
    if not isinstance(raw_path, str):
        return None
    clean = raw_path.replace("\\", "/").strip().lstrip("/")
    if not clean:
        return None
    prefix = f"{cfg.mirrors_dir}/"
    if clean.startswith(prefix):
        clean = clean[len(prefix):].lstrip("/")
    if not clean:
        return None
    mirrors_root_resolved = cfg.mirrors_root.resolve()
    try:
        candidate = (cfg.mirrors_root / clean).resolve()
    except OSError:
        return None
    if mirrors_root_resolved not in candidate.parents:
        return None
    return candidate


def _matches_recorded_failure(p: Path, st: os.stat_result, f_entry: Any) -> bool:
    if not isinstance(f_entry, dict):
        return False
    m_ns = f_entry.get("source_mtime_ns")
    m_sz = f_entry.get("source_size")
    if m_ns is not None and m_sz is not None:
        try:
            if int(m_ns) == int(st.st_mtime_ns) and int(m_sz) == int(st.st_size):
                return True
        except (TypeError, ValueError):
            pass
    f_hash = f_entry.get("hash")
    if isinstance(f_hash, str) and f_hash:
        try:
            return sha256_file(p) == f_hash
        except OSError:
            return False
    if m_ns is None and m_sz is None:
        parsed_at = parse_iso_epoch(str(f_entry.get("at") or ""))
        if parsed_at > 0.0 and st.st_mtime <= parsed_at + 1.5:
            return True
    return False


def _progress_label(rel: str) -> str:
    norm = str(rel).replace("\\", "/").strip("/")
    if not norm:
        return ""
    parts = [p for p in norm.split("/") if p]
    if len(parts) >= 2:
        return f"{parts[0]} / {parts[-1]}"
    return parts[0]


def sync_vault(
    vault: Path | str,
    *,
    source: str | None = None,
    list_only: bool = False,
    force: bool = False,
    include_all_images: bool = False,
    ocr_provider: OCRProvider | None = None,
    ocr_cmd: str | None = None,
    asr_cmd: str | None = None,
    vlm_provider: HttpVLMProvider | None = None,
    config_dir: Path | str | None = None,
    rebuild: bool = True,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict:
    """Incrementally convert new/modified sources into ``mirrors/`` + ``mirrors/.assets/`` and rebuild index."""
    last_emit_phase = ""
    last_emit_ts = 0.0

    def _emit(phase: str, done: int, total: int, current: str = "", *, force: bool = True) -> None:
        nonlocal last_emit_phase, last_emit_ts
        if on_progress is None:
            return
        now = time.monotonic()
        if not force and phase == last_emit_phase and (now - last_emit_ts) < 0.25:
            return
        last_emit_phase = phase
        last_emit_ts = now
        try:
            on_progress({"phase": phase, "done": done, "total": total, "current": current})
        except Exception:
            pass

    cfg = VaultConfig.load(vault)
    cfg.mirrors_root.mkdir(parents=True, exist_ok=True)
    if cfg.sources_path is None:
        cfg.sources_root.mkdir(parents=True, exist_ok=True)
    elif not cfg.sources_root.is_dir():
        raise FileNotFoundError(
            f"外部源目录当前不可访问或已移动：{cfg.sources_root}（历史索引已保留；请检查挂载点或使用重定位功能更新路径）"
        )

    console_vlm: HttpVLMProvider | None = None
    console_ocr_cmd = ""
    console_asr_cmd = ""
    if config_dir is not None:
        console_vlm, console_ocr_cmd = HttpVLMProvider.resolve_from_console_config(config_dir)
        console_asr_cmd = resolve_asr_cmd_from_console_config(config_dir)

    cmd_str = (ocr_cmd or os.environ.get("WCTX_OCR_CMD") or console_ocr_cmd or "").strip()
    ocr = ocr_provider or (CommandOCRProvider(cmd_str, method_name="cmd-ocr") if cmd_str else None)

    asr_str = (asr_cmd or os.environ.get("WCTX_ASR_CMD") or console_asr_cmd or "").strip()
    asr = CommandOCRProvider(asr_str, method_name="cmd-asr") if asr_str else None

    vlm = vlm_provider or HttpVLMProvider.from_env() or console_vlm

    lock_path = cfg.mirrors_root / ".sync.lock"
    with file_lock(
        lock_path,
        blocking=False,
        busy_message="Another sync process is already running on this vault",
    ):

        manifest_path = cfg.mirrors_root / ".manifest.json"
        failed_path = cfg.mirrors_root / ".failed.json"
        manifest: dict = {}
        if manifest_path.is_file():
            try:
                loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    manifest = loaded
            except (OSError, ValueError):
                manifest = {}

        failed_map: dict = {}
        if failed_path.is_file():
            try:
                loaded_f = json.loads(failed_path.read_text(encoding="utf-8"))
                if isinstance(loaded_f, dict):
                    failed_map = loaded_f
            except (OSError, ValueError):
                failed_map = {}
        prev_failed_map = dict(failed_map)

        candidates: list[tuple[Path, str, bool]] = []
        offline_mounts: list[dict[str, str]] = []
        skipped_image_dirs: dict[str, int] = {}
        online_roots: set[str] = set()
        root_candidate_counts: dict[str, int] = {}
        if source:
            rel = cfg.strip_source_prefix(source)
            resolved = cfg.resolve_source_rel(rel)
            if resolved is None:
                raise ValueError(f"Source file not found inside {cfg.sources_dir}/: {source}")
            target, _jail = resolved
            if not target.is_file():
                raise ValueError(f"Source file not found inside {cfg.sources_dir}/: {source}")
            reason = source_skip_reason(
                target, rel, cfg=cfg, explicit=True, include_all_images=include_all_images, has_asr=(asr is not None)
            )
            if reason is not None:
                raise ValueError(f"Source file rejected by policy ({reason}): {source}")
            candidates.append((target, rel, True))
        else:
            _emit("scanning", 0, 0, "")
            for mount_name, sroot in cfg.iter_source_roots():
                if not sroot.is_dir():
                    if mount_name:
                        offline_mounts.append({"name": mount_name, "path": str(sroot)})
                    continue
                online_roots.add(mount_name)
                mount_label = mount_name or sroot.name
                _emit("scanning", len(candidates), 0, mount_label, force=True)
                for dirpath, dirs, files in os.walk(sroot, topdown=True, followlinks=False):
                    dp = Path(dirpath)
                    dirs[:] = sorted(d for d in dirs if not (dp / d).is_symlink())
                    dir_rel = dp.relative_to(sroot).as_posix()
                    cur_dir_label = (
                        (f"{mount_name}/{dir_rel}" if dir_rel != "." else mount_name)
                        if mount_name
                        else (dir_rel if dir_rel != "." else sroot.name)
                    )
                    _emit(
                        "scanning",
                        len(candidates),
                        0,
                        cur_dir_label,
                        force=(dir_rel == "." or "/" not in dir_rel),
                    )
                    for fname in sorted(files):
                        p = dp / fname
                        if p.is_symlink() or not p.is_file():
                            continue
                        sub_rel = p.relative_to(sroot).as_posix()
                        rel = f"{mount_name}/{sub_rel}" if mount_name else sub_rel
                        reason = source_skip_reason(
                            p, rel, cfg=cfg, explicit=False, include_all_images=include_all_images, has_asr=(asr is not None)
                        )
                        if reason is not None:
                            if reason == "image-skipped-by-default":
                                parent_rel = str(PurePosixPath(rel).parent)
                                src_dir = (
                                    f"{cfg.source_prefix}{parent_rel}"
                                    if parent_rel and parent_rel != "."
                                    else cfg.source_prefix.rstrip("/")
                                )
                                skipped_image_dirs[src_dir] = skipped_image_dirs.get(src_dir, 0) + 1
                            continue
                        candidates.append((p, rel, False))
                        root_candidate_counts[mount_name] = root_candidate_counts.get(mount_name, 0) + 1
                        _emit(
                            "scanning",
                            len(candidates),
                            0,
                            _progress_label(rel),
                            force=(len(candidates) == 1 or len(candidates) % 200 == 0),
                        )
            candidates.sort(key=lambda item: item[1])

        pending: list[tuple[Path, str, str, bool]] = []
        up_to_date = 0
        if candidates:
            _emit("checking", 0, len(candidates), _progress_label(candidates[0][1]))
        for idx, (p, rel, is_explicit) in enumerate(candidates, start=1):
            _emit(
                "checking",
                idx,
                len(candidates),
                _progress_label(rel),
                force=(idx == 1 or idx == len(candidates) or idx % 50 == 0),
            )
            digest = sha256_file(p)
            prev = manifest.get(rel)
            mirror_rel = f"{rel}.md"
            mirror_file = cfg.mirrors_root / mirror_rel
            legacy_stem_mirror = (
                cfg.mirrors_root / f"{Path(rel).with_suffix('').as_posix()}.md"
                if p.suffix.lower() in {".txt", ".md", ".markdown", ".rst"}
                else None
            )
            has_mirror = mirror_file.is_file() or (legacy_stem_mirror is not None and legacy_stem_mirror.is_file())
            if (
                not force
                and isinstance(prev, dict)
                and prev.get("hash") == digest
                and has_mirror
                and not _needs_legacy_embedded_asset_backfill(cfg, rel, p.suffix)
            ):
                try:
                    p_stat = p.stat()
                    prev["source_size"] = int(p_stat.st_size)
                    prev["source_mtime_ns"] = int(p_stat.st_mtime_ns)
                except OSError:
                    pass
                up_to_date += 1
                continue
            pending.append((p, rel, digest, is_explicit))

        if list_only:
            return {
                "vault": cfg.name,
                "scanned": len(candidates),
                "up_to_date": up_to_date,
                "pending": [rel for _, rel, _, _ in pending],
            }

        converted = 0
        preserved = 0
        failed_now = 0

        if pending:
            _emit("extracting", 0, len(pending), _progress_label(pending[0][1]))

        for idx, (p, rel, pre_hash, is_explicit) in enumerate(pending, start=1):
            _emit("extracting", idx - 1, len(pending), _progress_label(rel))
            ext = p.suffix.lower()
            doc: ExtractedDocument | None = None
            asset_dir = cfg.mirrors_root / ".assets" / rel
            saved_assets: list[dict] = []

            if ext in AUDIO_VIDEO_EXTS:
                if asr is not None:
                    doc = asr.extract(p)
                else:
                    doc = ExtractedDocument(
                        method="asr-required",
                        markdown="",
                        pages=[],
                        page_count=0,
                        warnings=[f"Media {ext} requires WCTX_ASR_CMD or --asr-cmd"],
                        usable=False,
                    )
            elif ext in IMAGE_EXTS:
                direct_asset = {
                    "asset_id": p.name,
                    "name": p.name,
                    "source_direct": True,
                    "bytes": p.stat().st_size,
                    "mime": _mime_for_ext(ext),
                }
                saved_assets = [direct_asset]
                if vlm is not None:
                    cap = vlm.caption_image(p)
                    if cap:
                        md_cap = f"# {p.stem}\n\n{cap}\n"
                        doc = ExtractedDocument(
                            method="vlm-caption",
                            markdown=md_cap,
                            pages=[{"page_num": 0, "page_label": p.stem, "blocks": [{"type": "Text", "content": md_cap, "format": "markdown"}]}],
                            page_count=1,
                            embedded_media=saved_assets,
                            text_char_count=len(cap),
                            usable=True,
                        )
                if (doc is None or not doc.usable) and ocr is not None:
                    ocr_doc = ocr.extract(p)
                    if ocr_doc.usable:
                        ocr_doc.embedded_media = saved_assets
                        doc = ocr_doc
                if doc is None or not doc.usable:
                    # Register visual asset stub so path-based queries and MCP wiki_inspect_visual still work zero-dep
                    stub_md = (
                        f"# {p.stem}\n\n"
                        f"Visual figure `{cfg.source_prefix}{rel}` ({direct_asset['bytes']} bytes). "
                        f"Inspect full image via MCP `wiki_inspect_visual(source=\"{cfg.source_prefix}{rel}\")`.\n"
                    )
                    doc = ExtractedDocument(
                        method="visual-asset",
                        markdown=stub_md,
                        pages=[{"page_num": 0, "page_label": p.stem, "blocks": [{"type": "Text", "content": stub_md, "format": "markdown"}]}],
                        page_count=1,
                        visual_pages=[1],
                        embedded_media=saved_assets,
                        text_char_count=len(stub_md),
                        usable=True,
                    )
            elif supports_native(p):
                doc = extract_document(p)
                if doc.embedded_media:
                    saved_assets.extend(extract_archive_assets(p, asset_dir, doc.embedded_media))
                if ext == ".pdf" and doc.visual_pages:
                    saved_assets.extend(_render_pdf_visual_pages(p, asset_dir, doc.visual_pages))

                # Selective VLM captioning on extracted diagrams / sparse visual pages
                if saved_assets and vlm is not None:
                    fig_captions: list[str] = []
                    fig_total = min(12, len(saved_assets))
                    for a_idx, a_item in enumerate(saved_assets[:12], start=1):
                        _emit(
                            "extracting_visual",
                            idx - 1,
                            len(pending),
                            f"{_progress_label(rel)}（视觉解析 {a_idx}/{fig_total}）",
                        )
                        aid = a_item.get("asset_id") or ""
                        a_file = asset_dir / aid
                        if a_file.is_file():
                            cap = vlm.caption_image(a_file)
                            if cap:
                                fig_captions.append(f"### [Visual Figure: {aid}]\n\n{cap}")
                    if fig_captions:
                        extra_md = "\n\n## Extracted Visual Figures\n\n" + "\n\n".join(fig_captions) + "\n"
                        doc.markdown = (doc.markdown.rstrip() + extra_md) if doc.markdown else extra_md.lstrip()
                        doc.text_char_count += len(extra_md)
                        doc.usable = True

                # Fallback to CLI OCR if document text was unusable or visual pages need OCR
                if (not doc.usable or (doc.visual_pages and vlm is None)) and ocr is not None:
                    if not doc.usable:
                        ocr_doc = ocr.extract(p)
                        if ocr_doc.usable:
                            ocr_doc.embedded_media = saved_assets
                            doc = ocr_doc
                    elif saved_assets:
                        # Selective OCR ONLY on rendered visual pages rather than re-OCRing 50 text pages!
                        ocr_parts: list[str] = []
                        for a_item in saved_assets[:8]:
                            a_file = asset_dir / str(a_item.get("asset_id") or "")
                            if a_file.is_file():
                                sub_ocr = ocr.extract(a_file)
                                if sub_ocr.usable and sub_ocr.markdown.strip():
                                    ocr_parts.append(f"### [OCR Visual {a_file.name}]\n\n{sub_ocr.markdown.strip()}")
                        if ocr_parts:
                            doc.markdown = doc.markdown.rstrip() + "\n\n## OCR Visual Pages\n\n" + "\n\n".join(ocr_parts) + "\n"
                        else:
                            ocr_doc = ocr.extract(p)
                            if ocr_doc.usable:
                                ocr_doc.embedded_media = saved_assets
                                doc = ocr_doc
                    else:
                        ocr_doc = ocr.extract(p)
                        if ocr_doc.usable:
                            ocr_doc.embedded_media = saved_assets
                            doc = ocr_doc
            elif ext in LEGACY_OFFICE_EXTS and ocr is not None:
                doc = ocr.extract(p)

            post_hash = sha256_file(p)
            if post_hash != pre_hash:
                failed_now += 1
                failed_map[rel] = {
                    "error": "Source file changed during extraction; skipped write",
                    "at": iso_shanghai(),
                }
                continue

            mirror_rel = f"{rel}.md"
            mirror_file = cfg.mirrors_root / mirror_rel
            sidecar_file = cfg.mirrors_root / f"{rel}.json"

            if doc is None or not doc.usable:
                if mirror_file.is_file():
                    preserved += 1
                    continue
                failed_now += 1
                err_msg = "; ".join(doc.warnings) if (doc and doc.warnings) else "Extraction returned empty/unusable output"
                prev_fail = prev_failed_map.get(rel)
                prev_at = (
                    str(prev_fail.get("at") or "").strip()
                    if isinstance(prev_fail, dict)
                    and prev_fail.get("hash") == post_hash
                    and prev_fail.get("error") == err_msg
                    else ""
                )
                fail_entry: dict[str, Any] = {
                    "error": err_msg,
                    "at": prev_at or iso_shanghai(),
                    "hash": post_hash,
                }
                try:
                    p_stat = p.stat()
                    fail_entry["source_size"] = int(p_stat.st_size)
                    fail_entry["source_mtime_ns"] = int(p_stat.st_mtime_ns)
                except OSError:
                    pass
                failed_map[rel] = fail_entry
                continue

            if saved_assets:
                doc.embedded_media = saved_assets

            if mirror_file.is_file():
                backup = cfg.mirrors_root / ".previous" / mirror_rel
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(mirror_file, backup)

            now_iso = iso_shanghai()
            source_ref = f"{cfg.source_prefix}{rel}"
            src_mtime, src_author = _extract_upstream_source_meta(p)
            frontmatter = (
                "---\n"
                f'source: "{source_ref}"\n'
                f'source_hash: "{post_hash}"\n'
                f'converted_at: "{now_iso}"\n'
                f'converter: "{doc.method}"\n'
                "---\n\n"
            )
            _atomic_write(mirror_file, frontmatter + doc.markdown)

            sidecar = doc.as_sidecar()
            sidecar.update({
                "source": source_ref,
                "source_hash": post_hash,
                "converted_at": now_iso,
            })
            _atomic_write(sidecar_file, json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n")

            try:
                p_stat = p.stat()
            except OSError:
                p_stat = None

            entry: dict = {
                "hash": post_hash,
                "mirror": mirror_rel,
                "converter": doc.method,
                "converted_at": now_iso,
            }
            if p_stat is not None:
                entry["source_size"] = int(p_stat.st_size)
                entry["source_mtime_ns"] = int(p_stat.st_mtime_ns)
            if src_mtime:
                entry["source_mtime"] = src_mtime
            if src_author:
                entry["source_author"] = src_author
            if saved_assets:
                entry["assets_count"] = len(saved_assets)
            if is_explicit:
                entry["explicit"] = True
            manifest[rel] = entry
            failed_map.pop(rel, None)
            converted += 1

        if pending:
            _emit("extracting", len(pending), len(pending), "")

        pruned = 0
        if source is None:
            mount_names = [mname for mname, _ in cfg.source_mounts]
            root_manifest_counts: dict[str, int] = {}
            for mrel, mentry in manifest.items():
                if not isinstance(mentry, dict):
                    continue
                om = _owner_mount_for_rel(mrel, mount_names)
                root_manifest_counts[om] = root_manifest_counts.get(om, 0) + 1
            guarded_roots = _guarded_empty_roots(cfg, online_roots, root_candidate_counts, root_manifest_counts)

            pruned_rels: list[str] = []
            for rel in sorted(manifest.keys()):
                if not isinstance(manifest.get(rel), dict):
                    continue
                owner_mount = _owner_mount_for_rel(rel, mount_names)
                if owner_mount not in online_roots or owner_mount in guarded_roots:
                    continue
                resolved = cfg.resolve_source_rel(rel)
                if resolved is None or not resolved[0].is_file():
                    pruned_rels.append(rel)

            pruned_entries = [(rel, manifest.pop(rel, None)) for rel in pruned_rels]
            for rel, _ in pruned_entries:
                failed_map.pop(rel, None)

            remaining_stems = {
                Path(k).with_suffix("").as_posix()
                for k in manifest
                if isinstance(manifest.get(k), dict)
                and Path(k).suffix.lower() in {".txt", ".md", ".markdown", ".rst"}
            }
            mirrors_root_resolved = cfg.mirrors_root.resolve()
            assets_root_resolved = (cfg.mirrors_root / ".assets").resolve()
            active_mirror_paths: set[Path] = set()
            for rem_rel, rem_entry in manifest.items():
                cand_list = [f"{rem_rel}.md", f"{rem_rel}.json"]
                if isinstance(rem_entry, dict):
                    for key in ("mirror", "output", "json"):
                        val = rem_entry.get(key)
                        if val:
                            cand_list.append(str(val))
                for rel_item in cand_list:
                    c_path = _resolve_mirror_candidate(cfg, rel_item)
                    if c_path is not None:
                        try:
                            active_mirror_paths.add(c_path.resolve())
                        except OSError:
                            pass

            for rel, entry in pruned_entries:
                md_candidates: list[Path] = []
                primary_md = _resolve_mirror_candidate(cfg, f"{rel}.md")
                if primary_md is not None:
                    md_candidates.append(primary_md)
                if isinstance(entry, dict):
                    for key in ("mirror", "output"):
                        cand = _resolve_mirror_candidate(cfg, entry.get(key))
                        if cand is not None and cand not in md_candidates:
                            md_candidates.append(cand)
                if Path(rel).suffix.lower() in {".txt", ".md", ".markdown", ".rst"}:
                    stem_rel = Path(rel).with_suffix("").as_posix()
                    if stem_rel not in remaining_stems and stem_rel not in manifest:
                        stem_cand = _resolve_mirror_candidate(cfg, f"{stem_rel}.md")
                        if stem_cand is not None and stem_cand not in md_candidates:
                            md_candidates.append(stem_cand)

                json_candidates: list[Path] = []
                primary_json = _resolve_mirror_candidate(cfg, f"{rel}.json")
                if primary_json is not None:
                    json_candidates.append(primary_json)
                if isinstance(entry, dict):
                    cand_j = _resolve_mirror_candidate(cfg, entry.get("json"))
                    if cand_j is not None and cand_j not in json_candidates:
                        json_candidates.append(cand_j)

                for cand_md in md_candidates:
                    try:
                        if cand_md.resolve() in active_mirror_paths:
                            continue
                    except OSError:
                        pass
                    if cand_md.is_file():
                        backup = cfg.mirrors_root / ".previous" / f"{rel}.md"
                        backup.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(cand_md, backup)
                        break

                for target_f in md_candidates + json_candidates:
                    try:
                        resolved_target = target_f.resolve()
                    except OSError:
                        continue
                    if resolved_target in active_mirror_paths:
                        continue
                    if mirrors_root_resolved in resolved_target.parents and resolved_target.is_file():
                        resolved_target.unlink(missing_ok=True)

                try:
                    asset_dir = (cfg.mirrors_root / ".assets" / rel).resolve()
                except OSError:
                    asset_dir = None
                if asset_dir is not None and assets_root_resolved in asset_dir.parents and asset_dir.is_dir():
                    shutil.rmtree(asset_dir, ignore_errors=True)

                pruned += 1

            for frel in list(failed_map.keys()):
                owner_mount = _owner_mount_for_rel(frel, mount_names)
                if owner_mount not in online_roots or owner_mount in guarded_roots:
                    continue
                resolved = cfg.resolve_source_rel(frel)
                if resolved is None or not resolved[0].is_file():
                    failed_map.pop(frel, None)

        _write_text_if_changed(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        if failed_map:
            _write_text_if_changed(failed_path, json.dumps(failed_map, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        elif failed_path.is_file():
            failed_path.unlink(missing_ok=True)

        if source is None and (candidates or not manifest):
            skipped_media_path = cfg.mirrors_root / ".skipped_media.json"
            if skipped_image_dirs:
                _write_text_if_changed(
                    skipped_media_path,
                    json.dumps(
                        {
                            "skipped_image_count": sum(skipped_image_dirs.values()),
                            "skipped_image_dirs": dict(sorted(skipped_image_dirs.items())),
                        },
                        ensure_ascii=False,
                        indent=2,
                        sort_keys=True,
                    )
                    + "\n",
                )
            elif skipped_media_path.is_file():
                skipped_media_path.unlink(missing_ok=True)

        index_summary = None
        if rebuild:
            _emit("rebuilding_index", 0, 0, "正在准备重建索引...")
            from .indexer import rebuild_index
            index_summary = rebuild_index(cfg.root, on_progress=on_progress)

        out = {
            "vault": cfg.name,
            "scanned": len(candidates),
            "up_to_date": up_to_date,
            "converted": converted,
            "preserved": preserved,
            "pruned": pruned,
            "failed": failed_now,
            "total_failed_recorded": len(failed_map),
            "offline_mounts": offline_mounts,
            "index": index_summary,
        }
        if cfg.sources_path is not None and not candidates and len(manifest) >= 5:
            out["warning"] = (
                f"External source directory '{cfg.sources_root}' currently returned 0 readable files "
                "(possible unmounted volume); existing mirrors and index were preserved."
            )
        return out


def detect_unsynced_sources(
    vault: Path | str,
    *,
    max_sample: int = 10,
    has_asr: bool | None = None,
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Lightweight read-only scanner comparing raw sources against ``mirrors/.manifest.json``."""
    cfg = VaultConfig.load(vault)
    eff_has_asr = has_asr
    if eff_has_asr is None and config_dir is not None:
        if os.environ.get("WCTX_ASR_CMD", "").strip() or resolve_asr_cmd_from_console_config(config_dir):
            eff_has_asr = True
    manifest_path = cfg.mirrors_root / ".manifest.json"
    manifest: dict[str, Any] = {}
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                manifest = loaded
        except (OSError, ValueError):
            manifest = {}

    failed_path = cfg.mirrors_root / ".failed.json"
    failed_map: dict[str, Any] = {}
    if failed_path.is_file():
        try:
            loaded_f = json.loads(failed_path.read_text(encoding="utf-8"))
            if isinstance(loaded_f, dict):
                failed_map = loaded_f
        except (OSError, ValueError):
            failed_map = {}

    exclude_pats = load_exclude_patterns(cfg.root)
    online_roots: set[str] = set()
    root_candidate_counts: dict[str, int] = {}
    candidates: list[tuple[Path, str]] = []

    for mount_name, sroot in cfg.iter_source_roots():
        if not sroot.is_dir():
            continue
        online_roots.add(mount_name)
        try:
            for dirpath, dirnames, filenames in os.walk(sroot, followlinks=False):
                dirnames[:] = sorted(
                    d for d in dirnames
                    if not (d.startswith(".") or d in SKIP_DIR_NAMES or d.endswith(".assets"))
                )
                dp = Path(dirpath)
                for fname in sorted(filenames):
                    p = dp / fname
                    if p.is_symlink() or not p.is_file():
                        continue
                    sub_rel = p.relative_to(sroot).as_posix()
                    rel = f"{mount_name}/{sub_rel}" if mount_name else sub_rel
                    if exclude_pats and is_excluded_source(f"{cfg.source_prefix}{rel}", exclude_pats):
                        continue
                    if source_skip_reason(p, rel, cfg=cfg, explicit=False, has_asr=eff_has_asr) is not None:
                        continue
                    candidates.append((p, rel))
                    root_candidate_counts[mount_name] = root_candidate_counts.get(mount_name, 0) + 1
        except OSError:
            continue

    candidates.sort(key=lambda item: item[1])
    new_paths: list[str] = []
    modified_paths: list[str] = []

    for p, rel in candidates:
        try:
            st = p.stat()
        except OSError:
            continue
        entry = manifest.get(rel)
        if not isinstance(entry, dict):
            if _matches_recorded_failure(p, st, failed_map.get(rel)):
                continue
            new_paths.append(rel)
            continue

        m_ns = entry.get("source_mtime_ns")
        m_sz = entry.get("source_size")
        matched_stat = False
        if m_ns is not None and m_sz is not None:
            try:
                if int(m_ns) == int(st.st_mtime_ns) and int(m_sz) == int(st.st_size):
                    matched_stat = True
            except (TypeError, ValueError):
                matched_stat = False
            if matched_stat:
                continue
        else:
            ts_candidates = [
                parse_iso_epoch(str(entry.get("source_mtime") or "")),
                parse_iso_epoch(str(entry.get("converted_at") or "")),
            ]
            parsed_ts = max(ts_candidates)
            if parsed_ts > 0.0 and st.st_mtime <= parsed_ts + 1.5:
                continue

        try:
            digest = sha256_file(p)
        except OSError:
            continue
        if digest != entry.get("hash"):
            if _matches_recorded_failure(p, st, failed_map.get(rel)):
                continue
            modified_paths.append(rel)

    mount_names = [mname for mname, _ in cfg.source_mounts]
    root_manifest_counts: dict[str, int] = {}
    for mrel, mentry in manifest.items():
        if not isinstance(mentry, dict):
            continue
        om = _owner_mount_for_rel(mrel, mount_names)
        root_manifest_counts[om] = root_manifest_counts.get(om, 0) + 1
    guarded_roots = _guarded_empty_roots(cfg, online_roots, root_candidate_counts, root_manifest_counts)

    deleted_paths: list[str] = []
    for rel in sorted(manifest.keys()):
        if not isinstance(manifest.get(rel), dict):
            continue
        if exclude_pats and is_excluded_source(f"{cfg.source_prefix}{rel}", exclude_pats):
            continue
        owner_mount = _owner_mount_for_rel(rel, mount_names)
        if owner_mount not in online_roots or owner_mount in guarded_roots:
            continue
        resolved = cfg.resolve_source_rel(rel)
        if resolved is None or not resolved[0].is_file():
            deleted_paths.append(rel)

    limit = max(0, int(max_sample))
    sample_paths = (modified_paths + new_paths + deleted_paths)[:limit]
    return {
        "unsynced_count": len(new_paths) + len(modified_paths) + len(deleted_paths),
        "new_count": len(new_paths),
        "modified_count": len(modified_paths),
        "deleted_count": len(deleted_paths),
        "sample_paths": sample_paths,
    }
