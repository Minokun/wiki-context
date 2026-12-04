#!/usr/bin/env python3
"""30-question evaluation harness (G8/G9) for wiki-context Assistant Q&A.

Usage:
  python3 examples/benchmark/run_assistant_eval.py --mock
  python3 examples/benchmark/run_assistant_eval.py --vault /path/to/vault --base-url ... --model ...
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

os.environ.setdefault("PYTHONHASHSEED", "0")

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from wiki_context.assistant import FIXED_NO_HIT_TEXT, answer  # noqa: E402
from wiki_context.context import Principal  # noqa: E402
from wiki_context.mcp_server import KBService  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


def _start_mock_llm_server() -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(n) if n > 0 else b"{}"
            body = json.loads(raw.decode("utf-8"))
            usr = str((body.get("messages") or [{}])[-1].get("content") or "")
            # Extract first evidence line for deterministic mock grounded reply
            m = re.search(r"\[1\] 出处: ([^\n]+)\n([^\n<]+)", usr)
            if m:
                reply = f"根据 {m.group(1)}：{m.group(2).strip()} [1]"
            else:
                reply = FIXED_NO_HIT_TEXT
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Connection", "close")
            self.end_headers()
            chunk = {"choices": [{"delta": {"content": reply}, "finish_reason": "stop"}]}
            self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/v1"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run 30-item Assistant Q&A evaluation (G8/G9)")
    parser.add_argument("--questions", default=str(Path(__file__).with_name("assistant_eval_questions.json")))
    parser.add_argument("--vault", default="", help="Vault path (required unless --mock)")
    parser.add_argument("--mock", action="store_true", help="Run offline with temporary corpus and mock LLM")
    parser.add_argument("--base-url", default=os.environ.get("WCTX_BASE_URL", ""))
    parser.add_argument("--model", default=os.environ.get("WCTX_MODEL", ""))
    parser.add_argument("--protocol", default=os.environ.get("WCTX_LLM_PROTOCOL", "openai"))
    parser.add_argument("--api-key", default=os.environ.get("WCTX_API_KEY", ""))
    args = parser.parse_args()

    spec = json.loads(Path(args.questions).read_text(encoding="utf-8"))
    questions = spec["questions"]

    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    mock_srv: ThreadingHTTPServer | None = None
    try:
        if args.mock:
            tmp_ctx = tempfile.TemporaryDirectory()
            vpath = Path(tmp_ctx.name) / "eval-vault"
            init_vault(vpath, layout="zh", name="EvalVault")
            for doc in spec["corpus"]:
                p = vpath / doc["path"]
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(doc["content"], encoding="utf-8")
            sync_vault(vpath)
            mock_srv, mock_url = _start_mock_llm_server()
            llm_rt = {
                "protocol": "openai",
                "base_url": mock_url,
                "model": "mock-eval",
                "api_key": "mock-key",
                "disable_thinking": True,
            }
        else:
            if not args.vault or not args.base_url or not args.model:
                parser.error("--vault, --base-url, and --model are required unless --mock is set")
            vpath = Path(args.vault).expanduser().resolve()
            llm_rt = {
                "protocol": args.protocol,
                "base_url": args.base_url,
                "model": args.model,
                "api_key": args.api_key,
                "disable_thinking": True,
            }

        svc = KBService(vpath)
        principal = Principal(uid="eval-admin", groups=("admin",), allowed_vaults=("*",))

        def _retrieve(q: str, ext: list[str] | None) -> dict[str, Any]:
            snap = svc._get_snapshot()
            return svc.context_engine.build(
                snap,
                q,
                expanded_terms=ext,
                principal=principal,
                resolve_mirror_fn=lambda s, r: svc._resolve_mirror_jailed(snap, s, r),
                exclude_patterns=svc.exclude_patterns,
                include_debug=True,
            )

        out_of_bounds_refs = 0
        unanswerable_ok = 0
        unanswerable_total = 0
        followup_ok = 0
        followup_total = 0
        topic_switch_ok = 0
        topic_switch_total = 0
        g9_rows: list[dict[str, Any]] = []

        for item in questions:
            citations: list[dict[str, Any]] = []
            chunks: list[str] = []
            err = ""
            for ev, payload in answer(
                retrieve_fn=_retrieve,
                question=item["question"],
                history=item.get("history"),
                llm_runtime=llm_rt,
            ):
                if ev == "evidence":
                    citations = list(payload.get("citations") or [])
                elif ev == "delta":
                    chunks.append(str(payload))
                elif ev == "error":
                    err = str(payload)
            ans = "".join(chunks)
            valid_nums = {int(c["n"]) for c in citations}
            for m in re.finditer(r"\[(\d+)\]", ans):
                if int(m.group(1)) not in valid_nums:
                    out_of_bounds_refs += 1

            cat = item["category"]
            if cat == "unanswerable":
                unanswerable_total += 1
                if FIXED_NO_HIT_TEXT in ans:
                    unanswerable_ok += 1
            elif cat in {"followup", "topic_switch"}:
                followup_total += 1
                exp = str(item.get("expected_source") or "")
                hit = any(exp in str(c.get("source") or "") for c in citations)
                if hit:
                    followup_ok += 1
                if cat == "topic_switch":
                    topic_switch_total += 1
                    if hit:
                        topic_switch_ok += 1
            elif cat == "answerable":
                g9_rows.append({
                    "id": item["id"],
                    "question": item["question"],
                    "answer": ans,
                    "sources": [c["source"] for c in citations[:4]],
                    "error": err,
                })

        print(json.dumps({
            "total_questions": len(questions),
            "out_of_bounds_citations": out_of_bounds_refs,
            "unanswerable_fixed_sentence": f"{unanswerable_ok}/{unanswerable_total}",
            "followup_evidence_hit": f"{followup_ok}/{followup_total}",
            "topic_switch_evidence_hit": f"{topic_switch_ok}/{topic_switch_total}",
            "g8_pass": (
                out_of_bounds_refs == 0
                and unanswerable_ok >= 3
                and followup_ok >= 13
                and topic_switch_ok >= 5
            ),
            "g9_review_sample_count": len(g9_rows),
        }, ensure_ascii=False, indent=2))
        return 0 if (out_of_bounds_refs == 0 and unanswerable_ok >= 3 and followup_ok >= 13 and topic_switch_ok >= 5) else 1
    finally:
        if mock_srv is not None:
            mock_srv.shutdown()
            mock_srv.server_close()
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
