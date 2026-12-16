"""Persistent conversation store for the AI assistant home with privacy & anti-resurrection guarantees."""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
from pathlib import Path
from typing import Any

from wiki_context.assistant import CancelToken
from wiki_context.state_lock import replace_with_retry
from wiki_context.time_utils import iso_shanghai

MAX_CONVERSATIONS = 200
CONV_ID_RE = re.compile(r"^conv_[a-zA-Z0-9_-]{4,64}$")

_CITATION_LOCATOR_KEYS = (
    "n",
    "vault_id",
    "vault_name",
    "layer",
    "source",
    "line_start",
    "line_end",
    "page_num",
    "note_id",
    "heading",
    "visual_assets",
    "origin_sources",
)


def _atomic_write_private_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON with strict owner-only 0600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, raw.encode("utf-8"))
        finally:
            os.close(fd)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        replace_with_retry(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _strip_citation_for_storage(cit: dict[str, Any]) -> dict[str, Any]:
    """Keep strictly location metadata (never snippet/text/errata_pins) and preserve page_num=0."""
    out: dict[str, Any] = {}
    for k in _CITATION_LOCATOR_KEYS:
        if k not in cit:
            continue
        val = cit[k]
        if k == "visual_assets":
            if isinstance(val, list):
                vis: list[str] = []
                for raw_a in val:
                    s_a = str(raw_a or "").strip()[:200]
                    if s_a and s_a not in vis:
                        vis.append(s_a)
                    if len(vis) >= 24:
                        break
                if vis:
                    out[k] = vis
            continue
        if k == "origin_sources":
            if isinstance(val, list):
                origs: list[str] = []
                for raw_o in val:
                    s_o = str(raw_o or "").strip()[:300]
                    if s_o and s_o not in origs:
                        origs.append(s_o)
                    if len(origs) >= 8:
                        break
                if origs:
                    out[k] = origs
            continue
        if k == "page_num":
            out[k] = int(val) if val is not None else None
        elif k in {"n", "line_start", "line_end"}:
            out[k] = int(val) if val is not None else None
        else:
            out[k] = str(val or "")
    return out


def _strip_tool_trace_for_storage(trace: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Sanitize tool execution trace entries for persistent history (no raw queries or excerpts)."""
    cleaned: list[dict[str, Any]] = []
    if not isinstance(trace, list):
        return cleaned
    for item in trace:
        if not isinstance(item, dict):
            continue
        entry: dict[str, Any] = {
            "round": int(item.get("round") or 0),
            "tool": str(item.get("tool") or ""),
            "vault": str(item.get("vault") or ""),
            "status": str(item.get("status") or ""),
            "hits": int(item.get("hits") or 0),
        }
        err = str(item.get("error") or "").strip()
        if err:
            entry["error"] = err[:240]
        cleaned.append(entry)
    return cleaned


class ConversationStore:
    """One-JSON-per-conversation store with 0600 privacy, tombstones, and vault-rename migration."""

    def __init__(self, root_dir: Path | str) -> None:
        self.root_dir = Path(root_dir).expanduser().resolve()
        self._lock = threading.RLock()
        self._tombstones: set[str] = set()
        self._active_tokens: dict[str, set[CancelToken]] = {}

    @staticmethod
    def validate_conv_id(conv_id: str) -> str:
        cid = str(conv_id or "").strip()
        if not CONV_ID_RE.match(cid):
            raise ValueError(f"非法的会话 ID: '{cid}'")
        return cid

    @staticmethod
    def new_conv_id() -> str:
        return f"conv_{secrets.token_hex(6)}"

    def _conv_path(self, conv_id: str) -> Path:
        cid = self.validate_conv_id(conv_id)
        return self.root_dir / f"{cid}.json"

    def _read_conv_unlocked(self, conv_id: str) -> dict[str, Any] | None:
        path = self._conv_path(conv_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and str(data.get("id") or "") == conv_id:
                return data
        except (OSError, ValueError):
            pass
        return None

    def register_active(self, conv_id: str, token: CancelToken) -> None:
        cid = self.validate_conv_id(conv_id)
        with self._lock:
            self._active_tokens.setdefault(cid, set()).add(token)

    def unregister_active(self, conv_id: str, token: CancelToken) -> None:
        cid = str(conv_id or "").strip()
        if not cid or not CONV_ID_RE.match(cid):
            return
        with self._lock:
            bag = self._active_tokens.get(cid)
            if bag is not None:
                bag.discard(token)
                if not bag:
                    self._active_tokens.pop(cid, None)

    def is_tombstoned(self, conv_id: str) -> bool:
        cid = str(conv_id or "").strip()
        with self._lock:
            return cid in self._tombstones

    def _prune_old_unlocked(self, *, keep_id: str = "") -> None:
        if not self.root_dir.is_dir():
            return
        files = [
            p
            for p in self.root_dir.iterdir()
            if p.is_file() and p.suffix == ".json" and CONV_ID_RE.match(p.stem)
        ]
        if len(files) <= MAX_CONVERSATIONS:
            return
        sortable: list[tuple[str, float, Path]] = []
        for p in files:
            upd = ""
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    upd = str(d.get("updated_at") or "")
            except (OSError, ValueError):
                pass
            try:
                mt = p.stat().st_mtime
            except OSError:
                mt = 0.0
            sortable.append((upd, mt, p))
        sortable.sort(key=lambda item: (item[0], item[1], item[2].name), reverse=True)
        for _, _, old_path in sortable[MAX_CONVERSATIONS:]:
            if old_path.stem == keep_id:
                continue
            try:
                old_path.unlink()
            except OSError:
                pass

    def begin_turn(
        self,
        *,
        conv_id: str,
        question: str,
        model_signature: dict[str, str],
        vault_ids: list[str],
    ) -> str:
        cid = self.validate_conv_id(conv_id)
        now = iso_shanghai()
        sig = {
            "base_url": str(model_signature.get("base_url") or "").strip().rstrip("/"),
            "model": str(model_signature.get("model") or "").strip(),
        }
        vids: list[str] = []
        for v in vault_ids:
            vs = str(v or "").strip()
            if vs and vs not in vids:
                vids.append(vs)

        with self._lock:
            if cid in self._tombstones:
                raise KeyError("Conversation was deleted")
            doc = self._read_conv_unlocked(cid)
            if doc is None:
                doc = {
                    "id": cid,
                    "title": question.strip()[:40] or "新对话",
                    "created_at": now,
                    "updated_at": now,
                    "model_signature": sig,
                    "vault_ids": vids,
                    "is_sensitive": False,
                    "turns": [],
                }
            else:
                existing_vids = [str(x).strip() for x in (doc.get("vault_ids") or []) if str(x).strip()]
                for vs in vids:
                    if vs not in existing_vids:
                        existing_vids.append(vs)
                doc["vault_ids"] = existing_vids
                if sig.get("base_url") or sig.get("model"):
                    doc["model_signature"] = sig
                doc["updated_at"] = now
                if not isinstance(doc.get("turns"), list):
                    doc["turns"] = []

            turn_id = f"turn_{secrets.token_hex(5)}"
            doc["turns"].append(
                {
                    "turn_id": turn_id,
                    "question": question,
                    "answer": "",
                    "status": "pending",
                    "retrieval_mode": "",
                    "tool_trace": [],
                    "citations": [],
                    "error": "",
                    "elapsed_ms": 0.0,
                    "created_at": now,
                    "updated_at": now,
                }
            )
            _atomic_write_private_json(self._conv_path(cid), doc)
            self._prune_old_unlocked(keep_id=cid)
            return turn_id

    def finish_turn(
        self,
        *,
        conv_id: str,
        turn_id: str,
        answer: str,
        status: str,
        retrieval_mode: str = "",
        tool_trace: list[dict[str, Any]] | None = None,
        citations: list[dict[str, Any]] | None = None,
        error: str = "",
        elapsed_ms: float = 0.0,
    ) -> bool:
        cid = self.validate_conv_id(conv_id)
        now = iso_shanghai()
        stripped_cits = [
            _strip_citation_for_storage(c) for c in (citations or []) if isinstance(c, dict)
        ]
        stripped_trace = _strip_tool_trace_for_storage(tool_trace)

        with self._lock:
            if cid in self._tombstones:
                return False
            doc = self._read_conv_unlocked(cid)
            if doc is None:
                return False
            turns = doc.get("turns") if isinstance(doc.get("turns"), list) else []
            target = None
            for t in reversed(turns):
                if isinstance(t, dict) and str(t.get("turn_id") or "") == turn_id:
                    target = t
                    break
            if target is None:
                return False
            target["answer"] = str(answer or "")
            target["status"] = str(status or "done")
            target["retrieval_mode"] = str(retrieval_mode or "")
            target["tool_trace"] = stripped_trace
            target["citations"] = stripped_cits
            target["error"] = str(error or "")
            target["elapsed_ms"] = float(elapsed_ms or 0.0)
            target["updated_at"] = now
            doc["updated_at"] = now
            _atomic_write_private_json(self._conv_path(cid), doc)
            return True

    def delete(self, conv_id: str) -> bool:
        cid = self.validate_conv_id(conv_id)
        with self._lock:
            self._tombstones.add(cid)
            path = self._conv_path(cid)
            existed = path.is_file()
            if existed:
                try:
                    path.unlink()
                except OSError:
                    existed = False
            tokens = list(self._active_tokens.pop(cid, set()))
        for tok in tokens:
            tok.cancel(reason="user")
        return existed

    def rename_conversation(self, conv_id: str, title: str) -> dict[str, Any] | None:
        cid = self.validate_conv_id(conv_id)
        clean_title = " ".join(str(title or "").replace("\r", " ").replace("\n", " ").split()).strip()[:60]
        if not clean_title:
            raise ValueError("对话标题不能为空")
        with self._lock:
            if cid in self._tombstones:
                return None
            doc = self._read_conv_unlocked(cid)
            if doc is None:
                return None
            doc["title"] = clean_title
            _atomic_write_private_json(self._conv_path(cid), doc)
            turns = doc.get("turns") if isinstance(doc.get("turns"), list) else []
            last_status = str(turns[-1].get("status") or "") if turns and isinstance(turns[-1], dict) else ""
            return {
                "id": str(doc.get("id") or cid),
                "title": clean_title,
                "created_at": str(doc.get("created_at") or ""),
                "updated_at": str(doc.get("updated_at") or ""),
                "model_signature": doc.get("model_signature")
                if isinstance(doc.get("model_signature"), dict)
                else {"base_url": "", "model": ""},
                "vault_ids": [str(v) for v in (doc.get("vault_ids") or []) if str(v).strip()],
                "turn_count": len(turns),
                "last_status": last_status,
            }

    def list_conversations(self, *, limit: int = MAX_CONVERSATIONS, query: str = "") -> list[dict[str, Any]]:
        lim = max(1, min(MAX_CONVERSATIONS, int(limit or MAX_CONVERSATIONS)))
        q_low = str(query or "").strip().lower()
        with self._lock:
            if not self.root_dir.is_dir():
                return []
            summaries: list[dict[str, Any]] = []
            for p in self.root_dir.iterdir():
                if not p.is_file() or p.suffix != ".json" or not CONV_ID_RE.match(p.stem):
                    continue
                if p.stem in self._tombstones:
                    continue
                doc = self._read_conv_unlocked(p.stem)
                if doc is None:
                    continue
                turns = doc.get("turns") if isinstance(doc.get("turns"), list) else []
                title_s = str(doc.get("title") or "新对话")
                vids = [str(v) for v in (doc.get("vault_ids") or []) if str(v).strip()]
                if q_low:
                    matched = q_low in title_s.lower() or any(q_low in v.lower() for v in vids)
                    if not matched:
                        for t in turns:
                            if isinstance(t, dict) and q_low in str(t.get("question") or "").lower():
                                matched = True
                                break
                    if not matched:
                        continue
                last_status = str(turns[-1].get("status") or "") if turns and isinstance(turns[-1], dict) else ""
                summaries.append(
                    {
                        "id": str(doc.get("id") or p.stem),
                        "title": title_s,
                        "created_at": str(doc.get("created_at") or ""),
                        "updated_at": str(doc.get("updated_at") or ""),
                        "model_signature": doc.get("model_signature")
                        if isinstance(doc.get("model_signature"), dict)
                        else {"base_url": "", "model": ""},
                        "vault_ids": vids,
                        "turn_count": len(turns),
                        "last_status": last_status,
                    }
                )
            summaries.sort(key=lambda item: (item["updated_at"], item["id"]), reverse=True)
            return summaries[:lim]

    def get_conversation(self, conv_id: str) -> dict[str, Any] | None:
        cid = self.validate_conv_id(conv_id)
        with self._lock:
            if cid in self._tombstones:
                return None
            return self._read_conv_unlocked(cid)

    def rename_vault_id(self, old_id: str, new_id: str) -> int:
        old_s = str(old_id or "").strip()
        new_s = str(new_id or "").strip()
        if not old_s or not new_s or old_s == new_s:
            return 0
        updated = 0
        with self._lock:
            if not self.root_dir.is_dir():
                return 0
            for p in self.root_dir.iterdir():
                if not p.is_file() or p.suffix != ".json" or not CONV_ID_RE.match(p.stem):
                    continue
                if p.stem in self._tombstones:
                    continue
                doc = self._read_conv_unlocked(p.stem)
                if doc is None:
                    continue
                changed = False
                vids = doc.get("vault_ids")
                if isinstance(vids, list) and old_s in vids:
                    doc["vault_ids"] = list(dict.fromkeys(new_s if str(v) == old_s else str(v) for v in vids))
                    changed = True
                for turn in doc.get("turns") or []:
                    if not isinstance(turn, dict):
                        continue
                    for cit in turn.get("citations") or []:
                        if isinstance(cit, dict) and str(cit.get("vault_id") or "") == old_s:
                            cit["vault_id"] = new_s
                            changed = True
                    for tr in turn.get("tool_trace") or []:
                        if isinstance(tr, dict) and str(tr.get("vault") or "") == old_s:
                            tr["vault"] = new_s
                            changed = True
                if changed:
                    _atomic_write_private_json(p, doc)
                    updated += 1
        return updated
