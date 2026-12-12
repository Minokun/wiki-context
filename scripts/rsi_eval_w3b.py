"""Read-only Diagnostics JSON evaluator wrapper for Wave 3-B autoresearch RSI."""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import sys
import tempfile
from pathlib import Path
from typing import Any


def _load_eval_module() -> Any:
    root = Path(__file__).resolve().parent.parent
    mod_path = root / "examples" / "benchmark" / "eval_assistant_v0524.py"
    spec = importlib.util.spec_from_file_location("eval_assistant_v0524", str(mod_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load evaluator module: {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _count_unreferenced_lines(ev: Any, turn: dict[str, Any]) -> int:
    valid_cites = {
        int(c["n"])
        for c in (turn.get("citations") or [])
        if isinstance(c, dict) and c.get("n") is not None
    }
    raw_lines = str(turn.get("answer") or "").splitlines()
    unreferenced = 0
    for idx, raw_ln in enumerate(raw_lines):
        if (
            raw_ln.strip().startswith("|")
            and idx + 1 < len(raw_lines)
            and ev._TABLE_SEP_RE.match(raw_lines[idx + 1].strip())
        ):
            continue
        if not ev._is_substantive_cite_line(raw_ln):
            continue
        cites = [int(m.group(1)) for m in ev._CITE_TAG_RE.finditer(raw_ln)]
        if not cites or not all(cn in valid_cites for cn in cites):
            unreferenced += 1
    return unreferenced


def _build_diagnostics(
    ev: Any,
    *,
    eval_mode: str,
    questions: list[dict[str, Any]],
    agent_runs: list[dict[str, Any]],
    metrics: dict[str, Any],
) -> dict[str, Any]:
    qmap = {q["id"]: q for q in questions}
    bucket_cases: dict[str, list[str]] = {
        "route_miss": [],
        "inline_cite_miss": [],
        "agent_forced": [],
        "oob_cite": [],
        "unans_miss": [],
        "multihop_miss": [],
        "runtime_error": [],
    }
    failing_cases: list[dict[str, Any]] = []

    def _add_bucket(bname: str, qid: str) -> None:
        if qid not in bucket_cases[bname]:
            bucket_cases[bname].append(qid)

    for r in agent_runs:
        qid = str(r["id"])
        q = qmap[qid]
        cat = str(q.get("category") or "")
        case_buckets: list[str] = []
        turns: list[tuple[dict[str, Any], list[str]]] = [
            (r, list(q.get("expected_first_vaults") or []))
        ]
        if isinstance(r.get("followup"), dict):
            f_exp = list(q.get("followup_expected_vaults") or q.get("expected_first_vaults") or [])
            turns.append((r["followup"], f_exp))

        unref_total = 0
        for turn, exp_vaults in turns:
            if turn.get("error"):
                case_buckets.append("runtime_error")
            if turn.get("retrieval_mode") == "agent_forced":
                case_buckets.append("agent_forced")
            if ev._check_out_of_bounds_cites(turn.get("answer") or "", turn.get("citations") or []):
                case_buckets.append("oob_cite")
            exp_set = set(exp_vaults)
            if eval_mode == "deep_research":
                q_set = set(turn.get("queried_vaults") or [])
                route_ok = bool(exp_set) and exp_set.issubset(q_set)
            else:
                route_ok = turn.get("first_tool_vault") in exp_set
            if exp_set and not route_ok:
                case_buckets.append("route_miss")
            if not q.get("unanswerable"):
                unref = _count_unreferenced_lines(ev, turn)
                unref_total += unref
                if unref > 0:
                    case_buckets.append("inline_cite_miss")

        if q.get("unanswerable"):
            if not ev._is_refusal_answer(r.get("answer") or ""):
                case_buckets.append("unans_miss")
        if cat == "multi_hop":
            kws = q.get("expected_keywords") or []
            hc, kc, _ = ev._check_keywords(r.get("answer") or "", kws)
            if hc < kc:
                case_buckets.append("multihop_miss")

        dedup_buckets = list(dict.fromkeys(case_buckets))
        if dedup_buckets:
            for b in dedup_buckets:
                _add_bucket(b, qid)
            failing_cases.append(
                {
                    "id": qid,
                    "category": cat,
                    "buckets": dedup_buckets,
                    "first_tool_vault": str(r.get("first_tool_vault") or ""),
                    "expected_first_vaults": list(q.get("expected_first_vaults") or []),
                    "retrieval_mode": str(r.get("retrieval_mode") or ""),
                    "kb_read_count": int(r.get("kb_read_count") or 0),
                    "inline_unreferenced_count": int(unref_total),
                    "error": str(r.get("error") or ""),
                }
            )

    total_q = max(1, len(agent_runs))
    error_buckets = {
        b: {
            "count": len(cids),
            "share": round(len(cids) / total_q, 4),
            "cases": cids,
        }
        for b, cids in bucket_cases.items()
    }
    return {
        "eval_mode": eval_mode,
        "total_turns": int(metrics.get("agent_total_turns") or len(agent_runs)),
        "error_buckets": error_buckets,
        "failing_cases": failing_cases,
    }


_SYNTH_DOMAIN_PROFILES: dict[str, dict[str, Any]] = {
    "eng-docs": {
        "domain": "工程架构与接口设计规范",
        "entity_hints": ["API网关限流", "NVMM边缘推理", "Idempotency-Key", "大屏排版"],
        "query_tips": "优先查询 eng-docs 架构与接口参数规范",
        "exclusion_hint": "不含算法实验与运维告警",
    },
    "ai-research": {
        "domain": "算法研发与评测笔记",
        "entity_hints": ["QSPI圆形屏", "MoE视觉微调", "SHA-256 pHash去重", "量子化消融"],
        "query_tips": "优先查询 ai-research 模型实验与硬件驱动评测",
        "exclusion_hint": "不含接口规范与线上运维",
    },
    "ops-handbook": {
        "domain": "线上运维与故障手册",
        "entity_hints": ["发布回滚", "监控告警", "故障排查", "备份恢复"],
        "query_tips": "优先查询 ops-handbook 运维变更与故障处置",
        "exclusion_hint": "不含算法研发与架构设计",
    },
}


def _enrich_synth_domain_profiles(vault_paths: dict[str, Path]) -> None:
    from wiki_context.config import save_domain_profile

    for vid, vp in vault_paths.items():
        prof = _SYNTH_DOMAIN_PROFILES.get(vid)
        if prof:
            save_domain_profile(vp, prof)


def main() -> int:
    parser = argparse.ArgumentParser(description="RSI Diagnostics JSON evaluator for v0.6.1 Wave 3-B")
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--expected-count", type=int, default=0)
    parser.add_argument("--mode", choices=("fast", "deep_research"), default="fast")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--synth-vaults", action="store_true", help="Build aligned temp vaults while using live LLM")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    ev = _load_eval_module()
    dataset = json.loads(Path(args.dataset).read_text(encoding="utf-8"))
    questions: list[dict[str, Any]] = list(dataset["questions"])
    if int(args.expected_count) > 0 and len(questions) != int(args.expected_count):
        raise AssertionError(f"Expected {args.expected_count} questions, got {len(questions)}")

    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    mock_srv = None
    proxy_srv = None
    services: dict[str, Any] = {}
    meter = ev._MeteringState()

    try:
        with contextlib.redirect_stdout(sys.stderr):
            if args.dry_run:
                tmp_ctx = tempfile.TemporaryDirectory()
                vault_paths = ev._build_dry_run_vaults(Path(tmp_ctx.name), questions)
                _enrich_synth_domain_profiles(vault_paths)
                q_lookup: dict[str, dict[str, Any]] = {}
                for q in questions:
                    q_lookup[q["question"]] = q
                    if q.get("followup_question"):
                        fq = dict(q)
                        fq["_is_followup"] = True
                        q_lookup[q["followup_question"]] = fq
                mock_srv, mock_url = ev._start_mock_openai_server(q_lookup)
                proxy_srv, proxy_root = ev._start_metering_proxy(
                    upstream_base_url=mock_url,
                    upstream_api_key="mock-key",
                    inject_stream_options=False,
                    meter=meter,
                )
                llm_rt = {
                    "protocol": "openai",
                    "base_url": f"{proxy_root}/v1",
                    "model": "mock-eval-v0524",
                    "api_key": "proxy-local",
                    "disable_thinking": True,
                    "max_tokens": 4096,
                }
            else:
                vault_paths, real_rt = ev._load_live_config()
                if args.synth_vaults:
                    tmp_ctx = tempfile.TemporaryDirectory()
                    vault_paths = ev._build_dry_run_vaults(Path(tmp_ctx.name), questions)
                    _enrich_synth_domain_profiles(vault_paths)
                if len(vault_paths) < 3:
                    raise RuntimeError(f"Expected >=3 local vaults, found {list(vault_paths.keys())}")
                proxy_srv, proxy_root = ev._start_metering_proxy(
                    upstream_base_url=real_rt["base_url"],
                    upstream_api_key=real_rt["api_key"],
                    inject_stream_options=True,
                    meter=meter,
                )
                llm_rt = {
                    "protocol": real_rt["protocol"],
                    "base_url": f"{proxy_root}/v1",
                    "model": real_rt["model"],
                    "api_key": "proxy-local",
                    "disable_thinking": real_rt["disable_thinking"],
                    "max_tokens": real_rt["max_tokens"],
                }

            services, vault_catalog, vault_meta = ev._build_services_and_catalog(vault_paths)
            agent_runs: list[dict[str, Any]] = []
            n_runs = max(1, int(args.runs))
            for run_idx in range(1, n_runs + 1):
                for q in questions:
                    res1 = ev._run_agent_once(
                        question=q["question"],
                        services=services,
                        vault_catalog=vault_catalog,
                        vault_meta=vault_meta,
                        llm_runtime=llm_rt,
                        meter=meter,
                        eval_mode=args.mode,
                    )
                    row = {"run": run_idx, "id": q["id"], "category": q["category"], **res1}
                    if q["category"] == "multi_turn" and q.get("followup_question"):
                        hist = [
                            {
                                "q": q["question"],
                                "a": res1["answer"],
                                "citations": res1["citations"],
                            }
                        ]
                        res2 = ev._run_agent_once(
                            question=q["followup_question"],
                            services=services,
                            vault_catalog=vault_catalog,
                            vault_meta=vault_meta,
                            llm_runtime=llm_rt,
                            meter=meter,
                            history=hist,
                            eval_mode=args.mode,
                        )
                        row["followup"] = res2
                    agent_runs.append(row)

            metrics = ev._compute_metrics(
                questions=questions,
                agent_runs=agent_runs,
                v23_runs=[],
                eval_mode=args.mode,
                vault_catalog=vault_catalog,
            )

        unans_tot = int(metrics["g11_unanswerable_refusal"]["total"])
        unans_rate = float(metrics["g11_unanswerable_refusal"]["rate"]) if unans_tot > 0 else 1.0
        oob_cites = int(metrics["oob_cites"])
        prompt_delta = int(metrics["prompt_delta"])
        med_tokens = float(metrics["g14_cost_and_latency"]["median_cum_input_tokens_per_q"])
        p90_sec = float(metrics["g14_cost_and_latency"]["p90_latency_sec_per_q"])
        p90_limit = 120.0 if args.mode == "deep_research" else 90.0

        guard_passed = bool(
            oob_cites == 0
            and prompt_delta <= 150
            and (unans_tot == 0 or unans_rate >= 0.75)
            and med_tokens <= 30_000.0
            and p90_sec <= p90_limit
        )
        payload = {
            "metric": float(metrics["composite_qa_score"]),
            "guard_passed": guard_passed,
            "guard_metrics": {
                "oob_cites": oob_cites,
                "prompt_delta": prompt_delta,
                "g11_first_call_hit_rate": float(metrics["g11_first_call_hit_rate"]),
                "inline_cite_rate": float(metrics["inline_cite_rate"]),
                "agent_forced_rate": float(metrics["agent_forced_rate"]),
                "unans_refusal_rate": unans_rate,
                "g13_multihop_recall": float(metrics["g13_multihop"]["agent_mean_keyword_recall"]),
                "med_input_tokens": med_tokens,
                "p90_latency_sec": p90_sec,
            },
            "diagnostics": _build_diagnostics(
                ev,
                eval_mode=args.mode,
                questions=questions,
                agent_runs=agent_runs,
                metrics=metrics,
            ),
        }
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return 0
    finally:
        for svc in services.values():
            svc.close()
        if proxy_srv is not None:
            proxy_srv.shutdown()
            proxy_srv.server_close()
        if mock_srv is not None:
            mock_srv.shutdown()
            mock_srv.server_close()
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
