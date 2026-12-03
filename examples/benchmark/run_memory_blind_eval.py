#!/usr/bin/env python3
"""M7b: Offline 30 Real-Session Blind Evaluation & Phase 2 Go/No-Go Scorer.

Usage:
  1. Export anonymized candidate memories from local Claude/Codex/Git sessions.
     Extraction runs in-memory only; nothing is written to ~/.wiki-context/memory/.
       PYTHONPATH=src python3 examples/benchmark/run_memory_blind_eval.py export \\
         --claude-dir ~/.claude/projects --codex-dir ~/.codex/sessions --git-repo .

  2. Grade in the browser (local-only server, labels saved back to the JSON file):
       PYTHONPATH=src python3 examples/benchmark/run_memory_blind_eval.py serve \\
         --input tmp/memory_blind_eval/blind_eval_candidates.json

     Rubric: A = high-value durable preference/rule/decision
             B = neutral / redundant / overly narrow
             C = junk / one-off debug noise / wrong / privacy violation

  3. Compute SNR & Junk Rate and evaluate the Phase 2 Go/No-Go gate:
       PYTHONPATH=src python3 examples/benchmark/run_memory_blind_eval.py score \\
         --input tmp/memory_blind_eval/blind_eval_candidates.json
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from wiki_context.memory_harvester import (  # noqa: E402
    _read_new_git_commits,
    extract_candidates,
    is_signal_utterance,
    is_subagent_jsonl,
    parse_jsonl_utterances,
    strip_noise_and_echo,
)

UI_HTML_PATH = Path(__file__).resolve().parent / "blind_eval_ui.html"
VALID_LABELS = ("A", "B", "C")
HIDDEN_FIELDS = ("source", "extractor")
MIN_SNR = 0.85
MAX_JUNK_EXCLUSIVE = 0.10


# --------------------------------------------------------------------------- #
# Export
# --------------------------------------------------------------------------- #

def _sample_jsonl_files(root_dir: Path, limit: int) -> list[Path]:
    if limit <= 0 or not root_dir.is_dir():
        return []
    files = [
        p
        for p in root_dir.rglob("*.jsonl")
        if p.is_file() and not p.is_symlink() and not is_subagent_jsonl(p)
    ]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files[:limit]


def _interleave(*lists: list[Any]) -> list[Any]:
    out: list[Any] = []
    longest = max((len(x) for x in lists), default=0)
    for i in range(longest):
        for lst in lists:
            if i < len(lst):
                out.append(lst[i])
    return out


def _session_context(utterances: list[str], limit: int = 6) -> list[str]:
    signals = [strip_noise_and_echo(u) for u in utterances]
    signals = [s for s in signals if is_signal_utterance(s)]
    return [s[:360] for s in signals[:limit]]


def _token_set(text: str) -> set[str]:
    low = (text or "").lower()
    tokens = set(re.findall(r"[a-z0-9_./-]{2,}", low))
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", text or ""):
        for idx in range(len(chunk) - 1):
            tokens.add(chunk[idx : idx + 2])
    return tokens


def _match_candidate_context(candidate: dict[str, Any], utterances: list[str], limit: int = 4) -> list[str]:
    cleaned = [strip_noise_and_echo(u) for u in utterances]
    cleaned = [c for c in cleaned if c]
    if not cleaned:
        return []
    query_parts = [
        str(candidate.get("text") or ""),
        str(candidate.get("why") or ""),
        " ".join(str(t) for t in (candidate.get("triggers") or [])),
    ]
    q_tokens = _token_set(" ".join(query_parts))
    if not q_tokens:
        return _session_context(cleaned, limit=min(3, limit))

    scored: list[tuple[float, int, str]] = []
    for pos, u in enumerate(cleaned):
        u_tokens = _token_set(u)
        overlap = len(q_tokens & u_tokens)
        if overlap <= 0:
            continue
        score = float(overlap) + (0.5 if is_signal_utterance(u) else 0.0)
        scored.append((score, pos, u))

    if not scored:
        return _session_context(cleaned, limit=min(3, limit))

    scored.sort(key=lambda item: (-item[0], item[1]))
    top = sorted(scored[:limit], key=lambda item: item[1])
    return [u[:360] for _, _, u in top]


_NON_PROJECT_DIRS = frozenset({"", "tmp", "workspace", "desktop", "documents", "codex", Path.home().name.lower()})
_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _infer_jsonl_project(jsonl_path: Path) -> str:
    """Best-effort repo/project name from JSONL metadata cwd without leaking full paths."""
    try:
        with jsonl_path.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(15):
                line = fh.readline(65536).strip()
                if not line:
                    continue
                obj = json.loads(line)
                if not isinstance(obj, dict):
                    continue
                cwd_raw = obj.get("cwd") or (obj.get("payload") or {}).get("cwd") or ""
                if not cwd_raw:
                    continue
                p = Path(str(cwd_raw))
                parts_low = [part.lower() for part in p.parts]
                # Codex scratch folders live directly under ~/Documents/Codex/<YYYY-MM-DD>/<slug>
                if "codex" in parts_low and "documents" in parts_low:
                    return ""
                name = p.name.strip()
                if name.lower() in _NON_PROJECT_DIRS or _DATE_DIR_RE.match(name):
                    return ""
                return name
    except (OSError, ValueError):
        return ""
    return ""


def _extract_session(job: dict[str, Any], *, use_llm: bool, config_dir: str | None) -> dict[str, Any]:
    kind = job["kind"]
    session_date = ""
    project = str(job.get("project") or "")
    try:
        if kind == "jsonl":
            p = Path(job["path"])
            try:
                session_date = dt.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d")
            except OSError:
                session_date = ""
            if not project:
                project = _infer_jsonl_project(p)
            utterances, _ = parse_jsonl_utterances(p, start_offset=0, max_bytes=16 * 1024 * 1024)
        elif kind == "git":
            utterances, _ = _read_new_git_commits(Path(job["path"]), last_sha="", max_commits=30)
        else:
            utterances = [str(u) for u in (job.get("utterances") or [])]
        cleaned_utterances = [strip_noise_and_echo(u) for u in utterances if strip_noise_and_echo(u)]
        cands = extract_candidates(
            cleaned_utterances,
            project=project,
            config_dir=config_dir,
            use_llm=use_llm,
        )
        return {
            **job,
            "session_date": session_date,
            "utterance_count": len(cleaned_utterances),
            "utterances": cleaned_utterances,
            "context": _session_context(cleaned_utterances),
            "candidates": cands,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            **job,
            "session_date": session_date,
            "utterance_count": 0,
            "utterances": [],
            "context": [],
            "candidates": [],
            "error": f"{type(exc).__name__}: {exc}",
        }


def run_export(args: argparse.Namespace) -> dict[str, Any]:
    out_dir = Path(args.output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    limit = max(1, int(args.limit))
    use_llm = not bool(args.no_llm)
    # LLM credentials come from the real config dir (~/.wiki-context or --config-dir);
    # extraction itself never writes to any memory store.
    config_dir = args.config_dir or None

    jobs: list[dict[str, Any]] = []
    if args.fixtures:
        fixtures = json.loads(Path(args.fixtures).read_text(encoding="utf-8"))
        sessions = fixtures.get("sessions", fixtures) if isinstance(fixtures, dict) else fixtures
        for sess in (sessions or []):
            jobs.append({
                "kind": "fixture",
                "source": f"fixture:{sess.get('source') or 'unnamed'}",
                "utterances": sess.get("utterances") or [],
                "project": str(sess.get("project") or ""),
            })

    git_jobs = [
        {"kind": "git", "source": f"git:{Path(r).expanduser().resolve().name}", "path": str(Path(r).expanduser().resolve())}
        for r in (args.git_repo or [])
        if (Path(r).expanduser() / ".git").exists()
    ]
    remaining = max(0, limit - len(jobs) - len(git_jobs))
    claude_files = _sample_jsonl_files(Path(args.claude_dir).expanduser(), remaining) if args.claude_dir else []
    codex_files = _sample_jsonl_files(Path(args.codex_dir).expanduser(), remaining) if args.codex_dir else []
    file_jobs = _interleave(
        [{"kind": "jsonl", "source": f"claude:{p.name}", "path": str(p)} for p in claude_files],
        [{"kind": "jsonl", "source": f"codex:{p.name}", "path": str(p)} for p in codex_files],
    )
    jobs.extend(git_jobs)
    jobs.extend(file_jobs[:remaining])
    jobs = jobs[:limit]

    done = 0
    lock = threading.Lock()

    def _run(job: dict[str, Any]) -> dict[str, Any]:
        nonlocal done
        res = _extract_session(job, use_llm=use_llm, config_dir=config_dir)
        with lock:
            done += 1
            print(
                f"[{done}/{len(jobs)}] {res['source']}: {len(res['candidates'])} candidates"
                + (f" (error: {res['error']})" if res.get("error") else ""),
                file=sys.stderr,
                flush=True,
            )
        return res

    workers = max(1, int(args.workers))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_run, jobs))

    candidates: list[dict[str, Any]] = []
    for s_idx, res in enumerate(results, start=1):
        sess_utts = res.get("utterances") or []
        sess_date = res.get("session_date") or ""
        for c in res["candidates"]:
            candidates.append({
                "session_slice": f"S{s_idx:02d}",
                "session_date": sess_date,
                "kind": c["kind"],
                "scope": c["scope"],
                "text": c["text"],
                "why": c.get("why") or "",
                "triggers": c.get("triggers") or [],
                "context": _match_candidate_context(c, sess_utts, limit=4) or res["context"],
                "label": "",
                "note": "",
                "source": res["source"],
                "extractor": c.get("extractor") or "",
            })

    # Shuffle so presentation order carries no session/source cues; IDs assigned after shuffling.
    random.Random(int(args.seed)).shuffle(candidates)
    for i, c in enumerate(candidates, start=1):
        c["candidate_id"] = f"eval-{i:03d}"

    public_rows = [{k: v for k, v in c.items() if k not in HIDDEN_FIELDS} for c in candidates]
    source_keys = [{"candidate_id": c["candidate_id"], "source": c["source"], "extractor": c["extractor"]} for c in candidates]

    cand_path = out_dir / "blind_eval_candidates.json"
    key_path = out_dir / "blind_eval_sources_key.json"
    sessions_path = out_dir / "blind_eval_sessions.json"
    _atomic_write_json(cand_path, public_rows)
    _atomic_write_json(key_path, source_keys)
    _atomic_write_json(sessions_path, [
        {
            "session_slice": f"S{i:02d}",
            "source": r["source"],
            "utterances": r["utterance_count"],
            "candidates": len(r["candidates"]),
            **({"error": r["error"]} if r.get("error") else {}),
        }
        for i, r in enumerate(results, start=1)
    ])

    llm_count = sum(1 for c in candidates if c["extractor"] == "harvester-llm")
    return {
        "sessions_sampled": len(results),
        "sessions_with_candidates": sum(1 for r in results if r["candidates"]),
        "session_errors": sum(1 for r in results if r.get("error")),
        "exported_candidates": len(candidates),
        "extractor_mix": {"llm": llm_count, "heuristic": len(candidates) - llm_count},
        "candidates_json": str(cand_path),
        "sources_key_json": str(key_path),
        "sessions_json": str(sessions_path),
    }


# --------------------------------------------------------------------------- #
# Score
# --------------------------------------------------------------------------- #

def compute_score(rows: list[dict[str, Any]], *, allow_partial: bool = False) -> dict[str, Any]:
    counts = {lbl: 0 for lbl in VALID_LABELS}
    by_kind: dict[str, dict[str, int]] = {}
    ungraded = 0
    for r in rows:
        lbl = str((r or {}).get("label") or "").strip().upper()
        if lbl not in counts:
            ungraded += 1
            continue
        counts[lbl] += 1
        kb = by_kind.setdefault(str(r.get("kind") or "unknown"), {lbl2: 0 for lbl2 in VALID_LABELS})
        kb[lbl] += 1

    total = sum(counts.values())
    report: dict[str, Any] = {
        "total_candidates": len(rows),
        "total_graded": total,
        "ungraded": ungraded,
        "counts": counts,
        "by_kind": by_kind,
        "thresholds": {"min_snr": MIN_SNR, "max_junk_rate_exclusive": MAX_JUNK_EXCLUSIVE},
    }
    if total == 0 or (ungraded > 0 and not allow_partial):
        report.update({
            "snr": round(counts["A"] / total, 4) if total else None,
            "junk_rate": round(counts["C"] / total, 4) if total else None,
            "gate_decision": "INCOMPLETE",
            "gate_passed": False,
        })
        return report

    snr = round(counts["A"] / total, 4)
    junk_rate = round(counts["C"] / total, 4)
    passed = (snr >= MIN_SNR) and (junk_rate < MAX_JUNK_EXCLUSIVE)
    report.update({
        "snr": snr,
        "junk_rate": junk_rate,
        "gate_decision": ("PASS (UNLOCK PHASE 2)" if passed else "NO-GO (FREEZE PHASE 2)")
        + (" [PARTIAL]" if ungraded else ""),
        "gate_passed": passed and ungraded == 0,
    })
    return report


def run_score(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    rows = json.loads(Path(args.input).read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not rows:
        return {"error": "No candidate rows found", "gate_passed": False}, 1
    report = compute_score(rows, allow_partial=bool(args.allow_partial))

    key_path = Path(args.input).with_name("blind_eval_sources_key.json")
    if key_path.is_file():
        try:
            keys = {k["candidate_id"]: k for k in json.loads(key_path.read_text(encoding="utf-8"))}
            by_ext: dict[str, dict[str, int]] = {}
            for r in rows:
                lbl = str(r.get("label") or "").strip().upper()
                if lbl not in VALID_LABELS:
                    continue
                ext = str(keys.get(r.get("candidate_id"), {}).get("extractor") or "unknown")
                by_ext.setdefault(ext, {x: 0 for x in VALID_LABELS})[lbl] += 1
            report["by_extractor"] = by_ext
        except (OSError, ValueError, KeyError, TypeError):
            pass

    if report.get("gate_decision") == "INCOMPLETE":
        report["error"] = f"Incomplete grading: total_graded={report['total_graded']}, ungraded={report['ungraded']}"
        return report, 1
    return report, (0 if report["gate_passed"] else 1)


# --------------------------------------------------------------------------- #
# Serve (local-only browser grading UI)
# --------------------------------------------------------------------------- #

def _atomic_write_json(path: Path, data: Any) -> None:
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class BlindEvalStore:
    """Thread-safe label store persisting directly into the candidates JSON file."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        rows = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rows, list):
            raise ValueError(f"{path} must contain a JSON list of candidates")
        self.rows: list[dict[str, Any]] = rows

    def public_rows(self) -> list[dict[str, Any]]:
        with self._lock:
            return [{k: v for k, v in r.items() if k not in HIDDEN_FIELDS} for r in self.rows]

    def set_label(self, candidate_id: str, label: str, note: str | None) -> dict[str, Any]:
        lbl = (label or "").strip().upper()
        if lbl and lbl not in VALID_LABELS:
            raise ValueError(f"label must be one of {VALID_LABELS} or empty")
        with self._lock:
            for r in self.rows:
                if r.get("candidate_id") == candidate_id:
                    r["label"] = lbl
                    if note is not None:
                        r["note"] = str(note)[:500]
                    _atomic_write_json(self.path, self.rows)
                    return {"candidate_id": candidate_id, "label": lbl, "note": r.get("note", "")}
        raise KeyError(candidate_id)

    def score(self) -> dict[str, Any]:
        with self._lock:
            return compute_score(self.rows, allow_partial=True)


def make_handler(store: BlindEvalStore) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "wctx-blind-eval/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # quiet by default
            return

        def _send_json(self, payload: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _same_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return True
            host = self.headers.get("Host", "")
            return urlsplit(origin).netloc == host

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if path in {"/", "/index.html"}:
                body = UI_HTML_PATH.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'")
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/candidates":
                self._send_json({"candidates": store.public_rows(), "file": str(store.path)})
                return
            if path == "/api/score":
                self._send_json(store.score())
                return
            self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            if urlsplit(self.path).path != "/api/label":
                self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
                return
            if not self._same_origin() or "application/json" not in (self.headers.get("Content-Type") or ""):
                self._send_json({"error": "forbidden"}, HTTPStatus.FORBIDDEN)
                return
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 64 * 1024)
                payload = json.loads(self.rfile.read(length) or b"{}")
                res = store.set_label(
                    str(payload.get("candidate_id") or ""),
                    str(payload.get("label") or ""),
                    payload.get("note") if "note" in payload else None,
                )
            except KeyError:
                self._send_json({"error": "unknown candidate_id"}, HTTPStatus.NOT_FOUND)
                return
            except (ValueError, TypeError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"saved": True, **res, "score": store.score()})

    return Handler


def run_serve(args: argparse.Namespace) -> int:
    store = BlindEvalStore(Path(args.input).expanduser().resolve())
    httpd = ThreadingHTTPServer((args.host, int(args.port)), make_handler(store))
    host, port = httpd.server_address[:2]
    print(f"Blind eval UI: http://{host}:{port}/  ({len(store.rows)} candidates, labels saved to {store.path})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="M7b offline blind evaluation harness for wiki-memory M1 harvester")
    sub = parser.add_subparsers(dest="action", required=True)

    p_exp = sub.add_parser("export", help="Export anonymized candidate memories into an evaluation folder")
    p_exp.add_argument("--claude-dir", default="", help="Claude Code projects JSONL directory")
    p_exp.add_argument("--codex-dir", default="", help="Codex sessions JSONL directory")
    p_exp.add_argument("--git-repo", action="append", default=[], help="Git repo path to scan (repeatable)")
    p_exp.add_argument("--fixtures", default="", help="Optional synthetic JSON fixtures file")
    p_exp.add_argument("--limit", type=int, default=30, help="Max sessions to sample (default: 30)")
    p_exp.add_argument("--output-dir", default="tmp/memory_blind_eval", help="Output directory for blind eval files")
    p_exp.add_argument("--config-dir", default="", help="wiki-context config dir for LLM settings (default: ~/.wiki-context)")
    p_exp.add_argument("--no-llm", action="store_true", help="Use zero-LLM heuristic extraction only")
    p_exp.add_argument("--workers", type=int, default=4, help="Parallel extraction workers (default: 4)")
    p_exp.add_argument("--seed", type=int, default=20261203, help="Shuffle seed for presentation order")

    p_sc = sub.add_parser("score", help="Score a labeled blind_eval_candidates.json and compute the Phase 2 gate")
    p_sc.add_argument("--input", required=True, help="Path to labeled blind_eval_candidates.json")
    p_sc.add_argument("--allow-partial", action="store_true", help="Score even if some items lack A/B/C labels")

    p_sv = sub.add_parser("serve", help="Serve a local browser UI for blind grading")
    p_sv.add_argument("--input", required=True, help="Path to blind_eval_candidates.json")
    p_sv.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_sv.add_argument("--port", type=int, default=8777, help="Bind port (default: 8777)")

    args = parser.parse_args(argv)
    if args.action == "export":
        rep = run_export(args)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    if args.action == "serve":
        return run_serve(args)
    rep, rc = run_score(args)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
