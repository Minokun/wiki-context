"""Sandboxed per-session workspace manager for Office & document authoring.

Provides:
- Persistent workspaces bound to ``conv_id`` (``~/.wiki-context/workspaces/{conv_id}/``,
  no 24h TTL) managing ``doc.ir.json``, ``snapshots/rev_{N}.json``,
  ``evidence_pool.json``, ``artifacts/{aid}.{docx,xlsx,pptx}``, ``previews/``,
  and ``sandbox/``.
- In-memory tracked ephemeral/incognito workspaces (``ephemeral_ws_id`` backed by
  ``tempfile.TemporaryDirectory(prefix="wctx-incog-")``) cleaned up only on
  explicit close, workspace switch, 30-minute idle timeout, or ``atexit`` —
  never deleted automatically at the end of a single turn.
- Per-workspace ``threading.RLock`` + ``base_rev`` CAS optimistic locking
  (raising ``WorkspaceConflictError`` with latest ``rev`` on mismatch).
- Block-level Diff Hunk generation, per-hunk Accept/Reject, and revision
  ``rollback(target_rev)``.
- Read-only ``copy_source_to_sandbox()`` using ``O_RDONLY | O_NOFOLLOW`` +
  64 MiB compressed/uncompressed Zip-bomb protection (never mutates source dir).
- Path-confined ``save_to_wiki_root()`` allowing writes strictly inside a local
  ``wiki_root`` directory.
"""

from __future__ import annotations

import atexit
import copy
import difflib
import errno
import io
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
import weakref
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .state_lock import atomic_write_bytes, atomic_write_json
from .time_utils import iso_shanghai

MAX_SANDBOX_SOURCE_BYTES = 64 * 1024 * 1024  # 64 MiB compressed & uncompressed guard
DEFAULT_EPHEMERAL_IDLE_SEC = 30 * 60.0        # 30 minutes idle timeout

_SAFE_WS_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_AID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_SUPPORTED_ARTIFACT_EXTS = frozenset({"docx", "xlsx", "pptx", "md", "pdf"})
_ARCHIVE_EXTS = frozenset({".docx", ".xlsx", ".pptx", ".potx", ".zip"})
_REMOTE_URI_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")

_LIVE_MANAGERS: weakref.WeakSet[SessionWorkspaceManager] = weakref.WeakSet()
_ATEXIT_REGISTERED = False
_ATEXIT_LOCK = threading.Lock()


class WorkspaceConflictError(RuntimeError):
    """Raised when a CAS ``base_rev`` check fails against the workspace's latest revision."""

    def __init__(self, ws_id: str, expected_rev: int, actual_rev: int, message: str = "") -> None:
        self.ws_id = ws_id
        self.expected_rev = int(expected_rev)
        self.actual_rev = int(actual_rev)
        self.latest_rev = self.actual_rev
        detail = message or (
            f"Workspace '{ws_id}' revision conflict: expected base_rev={self.expected_rev}, "
            f"latest rev={self.actual_rev}"
        )
        super().__init__(detail)


class WorkspaceSecurityError(PermissionError):
    """Raised when a sandbox copy or wiki_root write violates path/symlink/origin policy."""


class ZipBombError(ValueError):
    """Raised when a source file or archive exceeds the 64 MiB Zip-bomb guard."""


def _cleanup_live_managers() -> None:
    for mgr in list(_LIVE_MANAGERS):
        try:
            mgr.cleanup_all_ephemeral()
        except Exception:
            pass


def _ensure_atexit_hook() -> None:
    global _ATEXIT_REGISTERED
    with _ATEXIT_LOCK:
        if not _ATEXIT_REGISTERED:
            atexit.register(_cleanup_live_managers)
            _ATEXIT_REGISTERED = True


def _validate_ws_id(ws_id: str) -> str:
    clean = str(ws_id or "").strip()
    if not clean or ".." in clean or not _SAFE_WS_ID_RE.match(clean):
        raise ValueError(f"Invalid workspace ID '{ws_id}'")
    return clean


def _validate_aid(aid: str) -> str:
    clean = str(aid or "").strip()
    if not clean or ".." in clean or not _SAFE_AID_RE.match(clean):
        raise ValueError(f"Invalid artifact ID '{aid}'")
    return clean


def _normalize_blocks(blocks: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    norm: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, raw in enumerate(blocks):
        if not isinstance(raw, dict):
            raise ValueError(f"Block at index {idx} must be a dict")
        item = copy.deepcopy(raw)
        bid = str(item.get("block_id") or "").strip()
        if not bid or bid in seen_ids:
            bid = f"blk_{secrets.token_hex(6)}"
            while bid in seen_ids:
                bid = f"blk_{secrets.token_hex(6)}"
        seen_ids.add(bid)
        item["block_id"] = bid
        item["type"] = str(item.get("type") or "paragraph").strip() or "paragraph"
        item["text"] = str(item.get("text") if item.get("text") is not None else "")
        norm.append(item)
    return norm


def _block_signature(block: dict[str, Any]) -> str:
    return json.dumps(
        {
            "type": block.get("type", "paragraph"),
            "text": block.get("text", ""),
            "meta": block.get("meta"),
            "rows": block.get("rows"),
            "level": block.get("level"),
            "title": block.get("title"),
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def diff_blocks(
    old_blocks: Sequence[dict[str, Any]],
    new_blocks: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Compute block-level diff hunks preserving stable ``block_id`` identities."""
    old_list = [copy.deepcopy(b) for b in old_blocks]
    new_list = _normalize_blocks(new_blocks)

    old_keys = [str(b.get("block_id") or f"idx:{i}") for i, b in enumerate(old_list)]
    new_keys = [str(b.get("block_id") or f"idx:{i}") for i, b in enumerate(new_list)]

    matcher = difflib.SequenceMatcher(None, old_keys, new_keys, autojunk=False)
    hunks: list[dict[str, Any]] = []

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for off in range(i2 - i1):
                ob = old_list[i1 + off]
                nb = new_list[j1 + off]
                if _block_signature(ob) != _block_signature(nb):
                    hunks.append({
                        "hunk_id": f"hunk_{secrets.token_hex(5)}",
                        "op": "replace",
                        "block_id": ob["block_id"],
                        "anchor_block_id": ob["block_id"],
                        "index": i1 + off,
                        "before": ob,
                        "after": nb,
                        "status": "pending",
                    })
            continue

        if tag == "replace":
            pair_count = min(i2 - i1, j2 - j1)
            for off in range(pair_count):
                ob = old_list[i1 + off]
                nb = copy.deepcopy(new_list[j1 + off])
                hunks.append({
                    "hunk_id": f"hunk_{secrets.token_hex(5)}",
                    "op": "replace",
                    "block_id": ob["block_id"],
                    "anchor_block_id": ob["block_id"],
                    "index": i1 + off,
                    "before": ob,
                    "after": nb,
                    "status": "pending",
                })
            for off in range(pair_count, i2 - i1):
                ob = old_list[i1 + off]
                hunks.append({
                    "hunk_id": f"hunk_{secrets.token_hex(5)}",
                    "op": "delete",
                    "block_id": ob["block_id"],
                    "anchor_block_id": ob["block_id"],
                    "index": i1 + off,
                    "before": ob,
                    "after": None,
                    "status": "pending",
                })
            anchor_id = old_list[i2 - 1]["block_id"] if i2 > 0 else None
            for off in range(pair_count, j2 - j1):
                nb = new_list[j1 + off]
                hunks.append({
                    "hunk_id": f"hunk_{secrets.token_hex(5)}",
                    "op": "insert",
                    "block_id": nb["block_id"],
                    "anchor_block_id": anchor_id,
                    "index": i2,
                    "before": None,
                    "after": nb,
                    "status": "pending",
                })
                anchor_id = nb["block_id"]
        elif tag == "delete":
            for off in range(i1, i2):
                ob = old_list[off]
                hunks.append({
                    "hunk_id": f"hunk_{secrets.token_hex(5)}",
                    "op": "delete",
                    "block_id": ob["block_id"],
                    "anchor_block_id": ob["block_id"],
                    "index": off,
                    "before": ob,
                    "after": None,
                    "status": "pending",
                })
        elif tag == "insert":
            anchor_id = old_list[i1 - 1]["block_id"] if i1 > 0 else None
            for off in range(j1, j2):
                nb = new_list[off]
                hunks.append({
                    "hunk_id": f"hunk_{secrets.token_hex(5)}",
                    "op": "insert",
                    "block_id": nb["block_id"],
                    "anchor_block_id": anchor_id,
                    "index": i1,
                    "before": None,
                    "after": nb,
                    "status": "pending",
                })
                anchor_id = nb["block_id"]

    return hunks


def _apply_hunk_to_blocks(blocks: list[dict[str, Any]], hunk: dict[str, Any]) -> list[dict[str, Any]]:
    op = str(hunk.get("op") or "").strip().lower()
    bid = str(hunk.get("block_id") or "").strip()
    anchor_id = str(hunk.get("anchor_block_id") or "").strip()
    out = [copy.deepcopy(b) for b in blocks]

    if op == "replace":
        after = copy.deepcopy(hunk.get("after"))
        if not isinstance(after, dict):
            raise ValueError(f"Replace hunk '{hunk.get('hunk_id')}' missing 'after' block")
        for idx, b in enumerate(out):
            if b.get("block_id") == bid:
                after.setdefault("block_id", bid)
                out[idx] = after
                return _normalize_blocks(out)
        raise KeyError(f"Target block '{bid}' not found for replace hunk")

    if op == "delete":
        for idx, b in enumerate(out):
            if b.get("block_id") == bid:
                del out[idx]
                return _normalize_blocks(out)
        raise KeyError(f"Target block '{bid}' not found for delete hunk")

    if op == "insert":
        after = copy.deepcopy(hunk.get("after"))
        if not isinstance(after, dict):
            raise ValueError(f"Insert hunk '{hunk.get('hunk_id')}' missing 'after' block")
        if bid and not after.get("block_id"):
            after["block_id"] = bid
        if anchor_id:
            for idx, b in enumerate(out):
                if b.get("block_id") == anchor_id:
                    out.insert(idx + 1, after)
                    return _normalize_blocks(out)
        raw_idx = hunk.get("index")
        pos = int(raw_idx) if isinstance(raw_idx, int) else len(out)
        pos = max(0, min(pos, len(out)))
        out.insert(pos, after)
        return _normalize_blocks(out)

    raise ValueError(f"Unsupported hunk op '{op}'")


class _EphemeralEntry:
    def __init__(self, ws_id: str, temp_dir: tempfile.TemporaryDirectory[str], now: float) -> None:
        self.ws_id = ws_id
        self.temp_dir = temp_dir
        self.path = Path(temp_dir.name).resolve()
        self.created_at = now
        self.last_accessed = now


class SessionWorkspaceManager:
    """Thread-safe workspace manager for persistent (``conv_id``) and ephemeral sessions."""

    def __init__(
        self,
        workspaces_root: Path | str | None = None,
        *,
        idle_timeout_sec: float = DEFAULT_EPHEMERAL_IDLE_SEC,
        register_atexit: bool = True,
    ) -> None:
        if workspaces_root is not None:
            root = Path(workspaces_root).expanduser().resolve()
        else:
            wctx_home = os.environ.get("WCTX_HOME") or str(Path.home() / ".wiki-context")
            root = Path(wctx_home).expanduser().resolve() / "workspaces"
        self.workspaces_root = root
        self.idle_timeout_sec = max(1.0, float(idle_timeout_sec))
        self._mgr_lock = threading.Lock()
        self._ws_locks: dict[str, threading.RLock] = {}
        self._ephemeral: dict[str, _EphemeralEntry] = {}
        if register_atexit:
            _LIVE_MANAGERS.add(self)
            _ensure_atexit_hook()

    def get_lock(self, ws_id: str) -> threading.RLock:
        clean = _validate_ws_id(ws_id)
        with self._mgr_lock:
            lock = self._ws_locks.get(clean)
            if lock is None:
                lock = threading.RLock()
                self._ws_locks[clean] = lock
            return lock

    def is_ephemeral(self, ws_id: str) -> bool:
        with self._mgr_lock:
            return ws_id in self._ephemeral

    def _resolve_ws_dir(self, ws_id: str, *, create_persistent: bool = False) -> tuple[Path, bool]:
        clean = _validate_ws_id(ws_id)
        with self._mgr_lock:
            eph = self._ephemeral.get(clean)
            if eph is not None:
                eph.last_accessed = time.monotonic()
                return eph.path, True

        ws_dir = (self.workspaces_root / clean).resolve()
        if not ws_dir.is_relative_to(self.workspaces_root):
            raise WorkspaceSecurityError(f"Workspace path '{ws_dir}' escapes workspaces_root")
        if create_persistent:
            self._ensure_ws_layout(ws_dir, ws_id=clean, ephemeral=False)
        return ws_dir, False

    def _ensure_ws_layout(self, ws_dir: Path, *, ws_id: str, ephemeral: bool) -> None:
        ws_dir.mkdir(parents=True, exist_ok=True)
        for sub in ("snapshots", "artifacts", "previews", "sandbox"):
            (ws_dir / sub).mkdir(exist_ok=True)
        ir_path = ws_dir / "doc.ir.json"
        if not ir_path.is_file():
            init_doc = {
                "version": 1,
                "ws_id": ws_id,
                "conv_id": None if ephemeral else ws_id,
                "ephemeral": ephemeral,
                "rev": 0,
                "title": "",
                "blocks": [],
                "pending_hunks": [],
                "metadata": {},
                "updated_at": iso_shanghai(),
            }
            atomic_write_json(ir_path, init_doc, private_mode=True)
            atomic_write_json(ws_dir / "snapshots" / "rev_0.json", init_doc, private_mode=True)

    def get_workspace_dir(self, ws_id: str) -> Path:
        ws_dir, _ = self._resolve_ws_dir(ws_id, create_persistent=False)
        return ws_dir

    def open_workspace(self, conv_id: str) -> dict[str, Any]:
        """Open or initialize a persistent workspace bound to ``conv_id`` (no 24h TTL)."""
        clean = _validate_ws_id(conv_id)
        lock = self.get_lock(clean)
        with lock:
            ws_dir, eph = self._resolve_ws_dir(clean, create_persistent=True)
            if eph:
                raise ValueError(f"Workspace '{clean}' is currently registered as ephemeral")
            ir = self._read_ir_unlocked(ws_dir)
            return {
                "ws_id": clean,
                "conv_id": clean,
                "ephemeral": False,
                "path": str(ws_dir),
                "rev": ir["rev"],
                "doc": ir,
            }

    def create_ephemeral_workspace(self, ephemeral_ws_id: str | None = None) -> str:
        """Create an in-memory tracked incognito workspace backed by TemporaryDirectory."""
        ws_id = _validate_ws_id(ephemeral_ws_id or f"incog-{secrets.token_hex(6)}")
        lock = self.get_lock(ws_id)
        with lock:
            with self._mgr_lock:
                if ws_id in self._ephemeral:
                    self._ephemeral[ws_id].last_accessed = time.monotonic()
                    return ws_id
                td = tempfile.TemporaryDirectory(prefix="wctx-incog-")
                entry = _EphemeralEntry(ws_id, td, time.monotonic())
                self._ephemeral[ws_id] = entry
            self._ensure_ws_layout(entry.path, ws_id=ws_id, ephemeral=True)
        return ws_id

    def touch_ephemeral(self, ephemeral_ws_id: str) -> None:
        clean = _validate_ws_id(ephemeral_ws_id)
        with self._mgr_lock:
            entry = self._ephemeral.get(clean)
            if entry is None:
                raise KeyError(f"Unknown ephemeral workspace '{clean}'")
            entry.last_accessed = time.monotonic()

    def close_ephemeral(self, ephemeral_ws_id: str) -> bool:
        """Explicitly close and remove an ephemeral workspace."""
        clean = _validate_ws_id(ephemeral_ws_id)
        lock = self.get_lock(clean)
        with lock:
            with self._mgr_lock:
                entry = self._ephemeral.pop(clean, None)
            if entry is None:
                return False
            try:
                entry.temp_dir.cleanup()
            except OSError:
                shutil.rmtree(entry.path, ignore_errors=True)
            return True

    def switch_workspace(
        self,
        from_ws_id: str | None,
        to_ws_id: str | None = None,
        *,
        ephemeral_target: bool = False,
    ) -> dict[str, Any]:
        """Switch away from ``from_ws_id`` (cleaning it if ephemeral) and open target workspace."""
        if from_ws_id and from_ws_id != to_ws_id and self.is_ephemeral(from_ws_id):
            self.close_ephemeral(from_ws_id)
        if ephemeral_target:
            target_id = self.create_ephemeral_workspace(to_ws_id)
            ws_dir = self.get_workspace_dir(target_id)
            return {
                "ws_id": target_id,
                "ephemeral": True,
                "path": str(ws_dir),
                "rev": self.read_ir(target_id)["rev"],
            }
        if not to_ws_id:
            raise ValueError("to_ws_id is required when ephemeral_target=False")
        return self.open_workspace(to_ws_id)

    def cleanup_idle_ephemeral(self, *, now: float | None = None) -> list[str]:
        """Clean up ephemeral workspaces idle for at least ``idle_timeout_sec`` (default 30m)."""
        cur = time.monotonic() if now is None else float(now)
        with self._mgr_lock:
            expired = [
                ws_id
                for ws_id, entry in self._ephemeral.items()
                if (cur - entry.last_accessed) >= self.idle_timeout_sec
            ]
        cleaned: list[str] = []
        for ws_id in expired:
            if self.close_ephemeral(ws_id):
                cleaned.append(ws_id)
        return cleaned

    def cleanup_all_ephemeral(self) -> list[str]:
        with self._mgr_lock:
            ids = list(self._ephemeral.keys())
        cleaned: list[str] = []
        for ws_id in ids:
            if self.close_ephemeral(ws_id):
                cleaned.append(ws_id)
        return cleaned

    def _read_ir_unlocked(self, ws_dir: Path) -> dict[str, Any]:
        ir_path = ws_dir / "doc.ir.json"
        if not ir_path.is_file():
            raise FileNotFoundError(f"Workspace doc.ir.json not found in {ws_dir}")
        data = json.loads(ir_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Invalid doc.ir.json structure")
        return data

    def _require_ws_dir_unlocked(self, ws_id: str) -> tuple[Path, bool]:
        ws_dir, is_eph = self._resolve_ws_dir(ws_id, create_persistent=False)
        if not is_eph and not (ws_dir / "doc.ir.json").is_file():
            self._ensure_ws_layout(ws_dir, ws_id=_validate_ws_id(ws_id), ephemeral=False)
        return ws_dir, is_eph

    def read_ir(self, ws_id: str) -> dict[str, Any]:
        clean = _validate_ws_id(ws_id)
        lock = self.get_lock(clean)
        with lock:
            ws_dir, _ = self._require_ws_dir_unlocked(clean)
            return copy.deepcopy(self._read_ir_unlocked(ws_dir))

    def _commit_ir_unlocked(
        self,
        ws_dir: Path,
        *,
        ws_id: str,
        base_rev: int,
        new_state: dict[str, Any],
    ) -> dict[str, Any]:
        cur = self._read_ir_unlocked(ws_dir)
        cur_rev = int(cur.get("rev") or 0)
        if int(base_rev) != cur_rev:
            raise WorkspaceConflictError(ws_id, int(base_rev), cur_rev)

        next_rev = cur_rev + 1
        committed = copy.deepcopy(new_state)
        committed["version"] = 1
        committed["ws_id"] = ws_id
        committed["conv_id"] = cur.get("conv_id")
        committed["ephemeral"] = bool(cur.get("ephemeral"))
        committed["rev"] = next_rev
        committed["blocks"] = _normalize_blocks(committed.get("blocks") or [])
        committed["updated_at"] = iso_shanghai()

        atomic_write_json(ws_dir / "doc.ir.json", committed, private_mode=True)
        atomic_write_json(ws_dir / "snapshots" / f"rev_{next_rev}.json", committed, private_mode=True)
        return copy.deepcopy(committed)

    def write_ir(
        self,
        ws_id: str,
        *,
        base_rev: int,
        blocks: Sequence[dict[str, Any]],
        title: str | None = None,
        pending_hunks: list[dict[str, Any]] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean = _validate_ws_id(ws_id)
        lock = self.get_lock(clean)
        with lock:
            ws_dir, _ = self._require_ws_dir_unlocked(clean)
            cur = self._read_ir_unlocked(ws_dir)
            next_state = copy.deepcopy(cur)
            next_state["blocks"] = _normalize_blocks(blocks)
            if title is not None:
                next_state["title"] = str(title)
            if pending_hunks is not None:
                next_state["pending_hunks"] = copy.deepcopy(pending_hunks)
            if metadata is not None:
                next_state["metadata"] = copy.deepcopy(metadata)
            return self._commit_ir_unlocked(ws_dir, ws_id=clean, base_rev=base_rev, new_state=next_state)

    def generate_diff_hunks(
        self,
        ws_id: str,
        proposed_blocks: Sequence[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        clean = _validate_ws_id(ws_id)
        lock = self.get_lock(clean)
        with lock:
            ws_dir, _ = self._require_ws_dir_unlocked(clean)
            cur = self._read_ir_unlocked(ws_dir)
            return diff_blocks(cur.get("blocks") or [], proposed_blocks)

    def stage_diff_hunks(
        self,
        ws_id: str,
        *,
        base_rev: int,
        hunks: Sequence[dict[str, Any]] | None = None,
        proposed_blocks: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        clean = _validate_ws_id(ws_id)
        lock = self.get_lock(clean)
        with lock:
            ws_dir, _ = self._require_ws_dir_unlocked(clean)
            cur = self._read_ir_unlocked(ws_dir)
            if int(base_rev) != int(cur.get("rev") or 0):
                raise WorkspaceConflictError(clean, int(base_rev), int(cur.get("rev") or 0))
            if hunks is None:
                if proposed_blocks is None:
                    raise ValueError("Either hunks or proposed_blocks must be provided")
                staged = diff_blocks(cur.get("blocks") or [], proposed_blocks)
            else:
                staged = []
                for h in hunks:
                    item = copy.deepcopy(h)
                    item.setdefault("hunk_id", f"hunk_{secrets.token_hex(5)}")
                    item["status"] = "pending"
                    staged.append(item)
            next_state = copy.deepcopy(cur)
            next_state["pending_hunks"] = list(cur.get("pending_hunks") or []) + staged
            return self._commit_ir_unlocked(ws_dir, ws_id=clean, base_rev=base_rev, new_state=next_state)

    def accept_hunk(self, ws_id: str, hunk_id: str, *, base_rev: int) -> dict[str, Any]:
        clean = _validate_ws_id(ws_id)
        lock = self.get_lock(clean)
        with lock:
            ws_dir, _ = self._require_ws_dir_unlocked(clean)
            cur = self._read_ir_unlocked(ws_dir)
            cur_rev = int(cur.get("rev") or 0)
            if int(base_rev) != cur_rev:
                raise WorkspaceConflictError(clean, int(base_rev), cur_rev)

            pending = list(cur.get("pending_hunks") or [])
            target_idx = next((i for i, h in enumerate(pending) if h.get("hunk_id") == hunk_id), None)
            if target_idx is None:
                raise KeyError(f"Pending hunk '{hunk_id}' not found in workspace '{clean}'")

            hunk = pending.pop(target_idx)
            new_blocks = _apply_hunk_to_blocks(list(cur.get("blocks") or []), hunk)
            next_state = copy.deepcopy(cur)
            next_state["blocks"] = new_blocks
            next_state["pending_hunks"] = pending
            return self._commit_ir_unlocked(ws_dir, ws_id=clean, base_rev=base_rev, new_state=next_state)

    def reject_hunk(self, ws_id: str, hunk_id: str, *, base_rev: int) -> dict[str, Any]:
        clean = _validate_ws_id(ws_id)
        lock = self.get_lock(clean)
        with lock:
            ws_dir, _ = self._require_ws_dir_unlocked(clean)
            cur = self._read_ir_unlocked(ws_dir)
            cur_rev = int(cur.get("rev") or 0)
            if int(base_rev) != cur_rev:
                raise WorkspaceConflictError(clean, int(base_rev), cur_rev)

            pending = list(cur.get("pending_hunks") or [])
            target_idx = next((i for i, h in enumerate(pending) if h.get("hunk_id") == hunk_id), None)
            if target_idx is None:
                raise KeyError(f"Pending hunk '{hunk_id}' not found in workspace '{clean}'")

            pending.pop(target_idx)
            next_state = copy.deepcopy(cur)
            next_state["pending_hunks"] = pending
            return self._commit_ir_unlocked(ws_dir, ws_id=clean, base_rev=base_rev, new_state=next_state)

    def rollback(self, ws_id: str, target_rev: int, *, base_rev: int | None = None) -> dict[str, Any]:
        clean = _validate_ws_id(ws_id)
        lock = self.get_lock(clean)
        with lock:
            ws_dir, _ = self._require_ws_dir_unlocked(clean)
            cur = self._read_ir_unlocked(ws_dir)
            cur_rev = int(cur.get("rev") or 0)
            eff_base = cur_rev if base_rev is None else int(base_rev)
            if eff_base != cur_rev:
                raise WorkspaceConflictError(clean, eff_base, cur_rev)

            snap_path = ws_dir / "snapshots" / f"rev_{int(target_rev)}.json"
            if not snap_path.is_file():
                raise FileNotFoundError(f"Snapshot rev_{int(target_rev)} not found for workspace '{clean}'")
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
            next_state = copy.deepcopy(cur)
            next_state["title"] = str(snap.get("title") or "")
            next_state["blocks"] = copy.deepcopy(snap.get("blocks") or [])
            next_state["pending_hunks"] = copy.deepcopy(snap.get("pending_hunks") or [])
            next_state["metadata"] = copy.deepcopy(snap.get("metadata") or {})
            next_state["restored_from_rev"] = int(target_rev)
            return self._commit_ir_unlocked(ws_dir, ws_id=clean, base_rev=eff_base, new_state=next_state)

    # -- EvidencePool persistence ------------------------------------------- #

    def save_evidence_pool(self, ws_id: str, pool_or_items: Any) -> Path:
        clean = _validate_ws_id(ws_id)
        lock = self.get_lock(clean)
        with lock:
            ws_dir, _ = self._require_ws_dir_unlocked(clean)
            next_n: int | None = None
            if hasattr(pool_or_items, "to_snapshot") and callable(pool_or_items.to_snapshot):
                snap = pool_or_items.to_snapshot()
                if isinstance(snap, dict) and isinstance(snap.get("items"), list):
                    items = [dict(x) for x in snap["items"] if isinstance(x, dict)]
                    raw_next_n = snap.get("next_n")
                    next_n = int(raw_next_n) if isinstance(raw_next_n, int) else None
                elif isinstance(snap, list):
                    items = [dict(x) for x in snap if isinstance(x, dict)]
                else:
                    items = []
            elif hasattr(pool_or_items, "snapshot") and callable(pool_or_items.snapshot):
                snap_res = pool_or_items.snapshot()
                items = snap_res[0] if isinstance(snap_res, tuple) else snap_res
            elif isinstance(pool_or_items, dict) and isinstance(pool_or_items.get("items"), list):
                items = [dict(x) for x in pool_or_items["items"] if isinstance(x, dict)]
                raw_next_n = pool_or_items.get("next_n")
                next_n = int(raw_next_n) if isinstance(raw_next_n, int) else None
            elif isinstance(pool_or_items, list):
                items = list(pool_or_items)
            else:
                raise TypeError("Unsupported evidence pool object for serialization")

            payload: dict[str, Any] = {
                "version": 1,
                "ws_id": clean,
                "items": items,
                "updated_at": iso_shanghai(),
            }
            if next_n is not None:
                payload["next_n"] = next_n
            ep_path = ws_dir / "evidence_pool.json"
            atomic_write_json(ep_path, payload, private_mode=True)
            return ep_path

    def load_evidence_pool(self, ws_id: str, *, pool_cls: type | None = None) -> Any:
        clean = _validate_ws_id(ws_id)
        lock = self.get_lock(clean)
        with lock:
            ws_dir, _ = self._require_ws_dir_unlocked(clean)
            ep_path = ws_dir / "evidence_pool.json"
            raw_obj: dict[str, Any] | None = None
            items: list[dict[str, Any]] = []
            if ep_path.is_file():
                raw = json.loads(ep_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    raw_obj = raw
                    raw_items = raw.get("items")
                    if isinstance(raw_items, dict) and isinstance(raw_items.get("items"), list):
                        raw_items = raw_items["items"]
                    if isinstance(raw_items, list):
                        items = [dict(x) for x in raw_items if isinstance(x, dict)]
                elif isinstance(raw, list):
                    items = [dict(x) for x in raw if isinstance(x, dict)]

            if pool_cls is not None:
                if hasattr(pool_cls, "from_snapshot") and callable(pool_cls.from_snapshot):
                    snap_arg = (
                        {
                            "version": 1,
                            "next_n": raw_obj.get("next_n"),
                            "items": items,
                        }
                        if isinstance(raw_obj, dict) and raw_obj.get("next_n") is not None
                        else items
                    )
                    return pool_cls.from_snapshot(snap_arg)
                pool = pool_cls()
                if hasattr(pool, "_items") and isinstance(pool._items, list):
                    pool._items.extend(copy.deepcopy(items))
                return pool
            return items

    # -- Artifacts & Previews ----------------------------------------------- #

    def save_artifact(
        self,
        ws_id: str,
        *,
        aid: str,
        ext: str,
        data: bytes,
        rev: int | None = None,
    ) -> Path:
        clean_ws = _validate_ws_id(ws_id)
        clean_aid = _validate_aid(aid)
        clean_ext = str(ext or "").strip().lower().lstrip(".")
        if clean_ext not in _SUPPORTED_ARTIFACT_EXTS:
            raise ValueError(f"Unsupported artifact extension '.{clean_ext}'")
        lock = self.get_lock(clean_ws)
        with lock:
            ws_dir, _ = self._require_ws_dir_unlocked(clean_ws)
            art_path = (ws_dir / "artifacts" / f"{clean_aid}.{clean_ext}").resolve()
            atomic_write_bytes(art_path, bytes(data), private_mode=True)
            if rev is not None:
                meta_path = ws_dir / "artifacts" / f"{clean_aid}.meta.json"
                atomic_write_json(
                    meta_path,
                    {
                        "aid": clean_aid,
                        "ext": clean_ext,
                        "rev": int(rev),
                        "bytes": len(data),
                        "updated_at": iso_shanghai(),
                    },
                    private_mode=True,
                )
            return art_path

    def get_artifact_path(self, ws_id: str, aid: str, ext: str | None = None) -> Path | None:
        clean_ws = _validate_ws_id(ws_id)
        clean_aid = _validate_aid(aid)
        lock = self.get_lock(clean_ws)
        with lock:
            ws_dir, _ = self._require_ws_dir_unlocked(clean_ws)
            art_dir = ws_dir / "artifacts"
            if ext is not None:
                clean_ext = str(ext).strip().lower().lstrip(".")
                cand = art_dir / f"{clean_aid}.{clean_ext}"
                return cand if cand.is_file() else None
            for cand_ext in ("docx", "xlsx", "pptx", "md", "pdf"):
                cand = art_dir / f"{clean_aid}.{cand_ext}"
                if cand.is_file():
                    return cand
            return None

    def get_preview_dir(self, ws_id: str, aid: str, rev: int) -> Path:
        clean_ws = _validate_ws_id(ws_id)
        clean_aid = _validate_aid(aid)
        lock = self.get_lock(clean_ws)
        with lock:
            ws_dir, _ = self._require_ws_dir_unlocked(clean_ws)
            pdir = (ws_dir / "previews" / clean_aid / f"rev_{int(rev)}").resolve()
            pdir.mkdir(parents=True, exist_ok=True)
            return pdir

    # -- Read-only Source -> Sandbox copy & Local wiki_root save ------------ #

    def copy_source_to_sandbox(
        self,
        ws_id: str,
        source_path: Path | str,
        *,
        allowed_roots: Sequence[Path | str] | None = None,
        max_bytes: int = MAX_SANDBOX_SOURCE_BYTES,
        max_uncompressed_bytes: int = MAX_SANDBOX_SOURCE_BYTES,
        dest_name: str | None = None,
    ) -> Path:
        """Read ``source_path`` via ``O_RDONLY | O_NOFOLLOW``, enforce 64 MiB Zip-bomb guard, copy into sandbox."""
        clean_ws = _validate_ws_id(ws_id)
        raw_src = Path(source_path).expanduser()
        if allowed_roots is not None:
            resolved_src = raw_src.resolve()
            roots = [Path(r).expanduser().resolve() for r in allowed_roots]
            if not any(resolved_src == rt or resolved_src.is_relative_to(rt) for rt in roots):
                raise WorkspaceSecurityError(
                    f"Source path '{resolved_src}' is outside allowed roots"
                )

        if raw_src.is_symlink():
            raise WorkspaceSecurityError(f"Refusing to follow symlink source '{raw_src}'")
        o_nofollow = getattr(os, "O_NOFOLLOW", 0)
        o_binary = getattr(os, "O_BINARY", 0)
        flags = os.O_RDONLY | o_nofollow | o_binary
        try:
            fd = os.open(str(raw_src), flags)
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.EACCES, errno.EPERM}:
                raise WorkspaceSecurityError(
                    f"Refusing to follow symlink or unreadable source '{raw_src}': {exc}"
                ) from exc
            raise

        chunks: list[bytes] = []
        total_read = 0
        fd_owned = True
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise WorkspaceSecurityError(f"Source '{raw_src}' is not a regular file")
            if st.st_size > max_bytes:
                raise ZipBombError(
                    f"Source file '{raw_src.name}' ({st.st_size} bytes) exceeds {max_bytes} bytes limit"
                )
            fh = os.fdopen(fd, "rb")
            fd_owned = False
            with fh:
                while True:
                    blk = fh.read(1024 * 1024)
                    if not blk:
                        break
                    total_read += len(blk)
                    if total_read > max_bytes:
                        raise ZipBombError(
                            f"Source file '{raw_src.name}' exceeds {max_bytes} bytes limit"
                        )
                    chunks.append(blk)
        finally:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass

        data = b"".join(chunks)
        suffix = raw_src.suffix.lower()
        if suffix in _ARCHIVE_EXTS or data.startswith(b"PK\x03\x04"):
            self._validate_zip_bomb(data, max_uncompressed_bytes=max_uncompressed_bytes)

        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(dest_name or raw_src.name).name)
        if not safe_name or safe_name in {".", ".."}:
            safe_name = f"source_{secrets.token_hex(4)}{suffix}"

        lock = self.get_lock(clean_ws)
        with lock:
            ws_dir, _ = self._require_ws_dir_unlocked(clean_ws)
            dest = (ws_dir / "sandbox" / safe_name).resolve()
            if not dest.is_relative_to((ws_dir / "sandbox").resolve()):
                raise WorkspaceSecurityError("Sandbox destination escapes sandbox directory")
            atomic_write_bytes(dest, data, private_mode=True)
            return dest

    @staticmethod
    def _validate_zip_bomb(data: bytes, *, max_uncompressed_bytes: int) -> None:
        try:
            with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
                declared_total = 0
                actual_total = 0
                for info in zf.infolist():
                    if info.file_size > max_uncompressed_bytes:
                        raise ZipBombError(
                            f"Archive member '{info.filename}' ({info.file_size} bytes) exceeds {max_uncompressed_bytes} bytes"
                        )
                    declared_total += max(0, info.file_size)
                    if declared_total > max_uncompressed_bytes:
                        raise ZipBombError(
                            f"Archive declared uncompressed size exceeds {max_uncompressed_bytes} bytes"
                        )
                    if info.is_dir():
                        continue
                    with zf.open(info, "r") as member_fh:
                        while True:
                            buf = member_fh.read(256 * 1024)
                            if not buf:
                                break
                            actual_total += len(buf)
                            if actual_total > max_uncompressed_bytes:
                                raise ZipBombError(
                                    f"Archive actual uncompressed stream exceeds {max_uncompressed_bytes} bytes"
                                )
        except zipfile.BadZipFile as exc:
            raise ValueError(f"Invalid OOXML/ZIP archive: {exc}") from exc

    def save_to_wiki_root(
        self,
        ws_id: str,
        *,
        wiki_root: Path | str,
        relative_path: str,
        content: bytes | str | None = None,
        artifact_id: str | None = None,
        artifact_ext: str | None = None,
        overwrite: bool = False,
    ) -> Path:
        """Persist workspace output strictly inside a local ``wiki_root`` directory."""
        clean_ws = _validate_ws_id(ws_id)
        wiki_str = str(wiki_root or "").strip()
        if not wiki_str or _REMOTE_URI_RE.match(wiki_str):
            raise WorkspaceSecurityError(f"Only local wiki_root paths are allowed, got '{wiki_root}'")

        raw_root = Path(wiki_str).expanduser()
        if raw_root.is_symlink():
            raise WorkspaceSecurityError(f"Refusing symlinked wiki_root '{raw_root}'")
        root_res = raw_root.resolve()
        if root_res.name in {"sources", "史料"}:
            raise WorkspaceSecurityError(f"Refusing to write into read-only sources directory '{root_res}'")
        if not root_res.is_dir():
            raise FileNotFoundError(f"Local wiki_root directory does not exist: '{root_res}'")

        rel_str = str(relative_path or "").strip().replace("\\", "/")
        rel_path = Path(rel_str)
        if not rel_str or rel_path.is_absolute() or ".." in rel_path.parts or rel_str.startswith("/"):
            raise WorkspaceSecurityError(f"Invalid relative_path '{relative_path}' for wiki_root write")

        # Check intermediate components inside wiki_root for symlinks
        probe = root_res
        for part in rel_path.parts:
            probe = probe / part
            if probe.is_symlink():
                raise WorkspaceSecurityError(f"Refusing symlink inside target path '{probe}'")

        target = (root_res / rel_path).resolve()
        if not target.is_relative_to(root_res) or target == root_res:
            raise WorkspaceSecurityError(f"Target path '{target}' escapes wiki_root '{root_res}'")

        payload: bytes
        if artifact_id is not None:
            art_path = self.get_artifact_path(clean_ws, artifact_id, ext=artifact_ext)
            if art_path is None:
                raise FileNotFoundError(f"Artifact '{artifact_id}' not found in workspace '{clean_ws}'")
            payload = art_path.read_bytes()
        elif isinstance(content, bytes):
            payload = content
        elif isinstance(content, str):
            payload = content.encode("utf-8")
        else:
            raise ValueError("Either content or artifact_id must be provided")

        if target.exists() and not overwrite:
            raise FileExistsError(f"Target '{target}' already exists and overwrite=False")

        atomic_write_bytes(target, payload, private_mode=False)
        return target
