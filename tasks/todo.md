# Active Plan: Memory Module Iteration v0.5.21 (Phase 1) → v0.5.22 (GATED Phase 2)

> Design Spec: [docs/memory-upgrade-proposal-v0521.md](file:///Users/wxk/Desktop/workspace/wiki-context/docs/memory-upgrade-proposal-v0521.md) | Eval Spec: [docs/memory-evaluation-spec-v0521.md](file:///Users/wxk/Desktop/workspace/wiki-context/docs/memory-evaluation-spec-v0521.md) | Adversarial Verdict: [autoresearch/reason-261203-0002/summary.md](file:///Users/wxk/Desktop/workspace/wiki-context/autoresearch/reason-261203-0002/summary.md)

## Phase 1 (`v0.5.21`, 9.0d): Concurrency, `.inbox/` Isolation, Harvest & Empirical Gate
- [x] **Eval Spec**: Write 5-layer L0–L4 evaluation & red-team specification ([docs/memory-evaluation-spec-v0521.md](file:///Users/wxk/Desktop/workspace/wiki-context/docs/memory-evaluation-spec-v0521.md))
- [x] **PR-1 (`M4`, 2.0d)**: Single-DB `MEMORY_SCHEMA_VERSION=1` idempotent `PRAGMA table_info` + `ALTER TABLE ADD COLUMN` & `_extra_fm` passthrough; remove `executescript()` with transactional diff preserving `access_count`; split `_connect_ro()` (`?mode=ro`, `immutable=0`, `busy_timeout=10000`) & write `BEGIN IMMEDIATE`; pass `record_access=False` on all 6 read paths (`memory.py:1962,2347,2486`, `memory_mcp.py:360,377`, `cli.py:671`, `mcp_server.py:1498`) + [tests/test_memory_concurrency_and_ro.py](file:///Users/wxk/Desktop/workspace/wiki-context/tests/test_memory_concurrency_and_ro.py) (6 tests OK)
- [x] **PR-2 (`M4 + Inbox CLI`, 1.5d)**: Monotonic `trust_tier(0/1/2)` (block lower tiers from modifying/superseding/merging/archiving higher tiers; `CORE` requires `tier>=2`); fix `save(note_id=...)` archived whitewash; physical `.inbox/*.md` quarantine + `wctx memory inbox list/approve/reject` + `.inbox/rejected.jsonl` (30d SHA-256 dedup) + `wctx memory rebuild`; exact-prefix `apply_secret_scrub` (no generic Base64) across `telemetry.py`, `memory.py`, `memory_dream.py`; `console.json` + `incognito.json` privacy switches + `data_notice` + [tests/test_memory_inbox_and_trust.py](file:///Users/wxk/Desktop/workspace/wiki-context/tests/test_memory_inbox_and_trust.py) (5 tests OK)
- [x] **PR-3 (`M1`, 4.0d)**: Add [src/wiki_context/memory_harvester.py](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory_harvester.py) & extend [agent_triggers.py](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/agent_triggers.py) + [cli.py](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/cli.py) for Claude Code (`PreCompact/SessionEnd <150ms`) + Codex JSONL + Git commits (strip `tool_result`/MCP/`<system-reminder>`/`<SYSTEM_MESSAGE>`, `.harvest.lock`, `KILL agy Hook`, `DEFER Cursor`, env rollback flags `WCTX_MEMORY_HARVEST=0` / `WCTX_MEMORY_INBOX_ONLY=1`) + [tests/test_memory_harvester.py](file:///Users/wxk/Desktop/workspace/wiki-context/tests/test_memory_harvester.py) (6 tests OK)
- [x] **PR-4a (`M7a` Automated Gate)**: [tests/test_memory_gate_m7a.py](file:///Users/wxk/Desktop/workspace/wiki-context/tests/test_memory_gate_m7a.py) — 8-process 1000ops `BUSY==0` & `access_count` intact, warm 501-note `recall <30ms`, Claude hook `<150ms`, 30/30 (100%) red-team block, 50/50 benign `FPR<=2%` (**2/2 tests OK**)
- [ ] **PR-4b (`M7b` 30-Session Blind Gate — Unlock Condition for Phase 2)**: Export & score 30 real sessions using [examples/benchmark/run_memory_blind_eval.py](file:///Users/wxk/Desktop/workspace/wiki-context/examples/benchmark/run_memory_blind_eval.py) (`SNR>=85%`, junk `<10%`) for **Go/No-Go Gate Review**

## Phase 2 (`v0.5.22`, 3.0d — Implemented per User Authorization)
- [x] **PR-5 (`M2`, 1.5d)**: Standalone read-only `PORTRAIT.md` (`generate_portrait` / `read_portrait_summary` in [memory_dream.py](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory_dream.py), `wctx memory portrait` & `dream --portrait` in [cli.py](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/cli.py)) + optional `WCTX_PROFILE_INJECT<=350` in [agent_triggers.py](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/agent_triggers.py) (default `0`, isolated from `CORE.md` & SQLite via `_SYSTEM_MARKDOWN_FILES`) + [tests/test_memory_portrait_and_decisions.py](file:///Users/wxk/Desktop/workspace/wiki-context/tests/test_memory_portrait_and_decisions.py)
- [x] **PR-6 (`M3`, 1.5d)**: Minimal `episode + why + optional rejected_options` across [memory.py](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py), [memory_mcp.py](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory_mcp.py) (4 MCP tools intact), and [cli.py](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/cli.py) (FTS5 indexed, scrubbed, single-DB `v1` `ALTER TABLE` compatible) + [tests/test_memory_portrait_and_decisions.py](file:///Users/wxk/Desktop/workspace/wiki-context/tests/test_memory_portrait_and_decisions.py) (2 tests OK)

## Verification & Rollback Baseline
- [x] **Phase 1 & Phase 2 Full Regression (`v0.5.21 + v0.5.22`, PR-1..PR-6)**: `unittest discover -s tests -q` (**182/182 OK**, 38.149s), `wctx memory serve --test` (**OK**, tools=4, 14.53ms), `run_benchmark.py` (**4/4 (100.0%) + 1/1 Guardrail**, median 3.60ms), `run_hard_benchmark.py` (**8/8 (100.0%) | MRR 0.917 | Guardrail 100.0% | HARD_COMPOSITE_SCORE=99.4**)
- [ ] **Optional Runtime Calibration (`PR-4b M7b`)**: Run [examples/benchmark/run_memory_blind_eval.py](file:///Users/wxk/Desktop/workspace/wiki-context/examples/benchmark/run_memory_blind_eval.py) on 30 real local sessions to tune harvester prompts/heuristics (`WCTX_MEMORY_HARVEST=0` / `WCTX_MEMORY_INBOX_ONLY=1` / `WCTX_PROFILE_INJECT=0` rollback switches verified)

---

## Completed Milestones: Unified Agent Memory v2 (`wiki-context`)

## Checklist
- [x] **Step 0**: Write design doc ([docs/memory-architecture.md](file:///Users/wxk/Desktop/workspace/wiki-context/docs/memory-architecture.md)) and tracking checklist ([tasks/todo.md](file:///Users/wxk/Desktop/workspace/wiki-context/tasks/todo.md))
- [x] **Phase 1 (P0)**: Core `MemoryEngine` (WAL `memory.sqlite` FTS5, v2 schema, `triggers`, write-time dedup/conflict hints, `supersede`, `CORE.md`, `lint_memory`, `resolve_project_key`) + `wctx memory serve` MCP (`memory_mcp.py`) + `wctx memory` CLI + [tests/test_memory_v2_engine.py](file:///Users/wxk/Desktop/workspace/wiki-context/tests/test_memory_v2_engine.py)
- [x] **Phase 2 (P1)**: Vault KB integration (`context.py` `[W#]` errata fix + `MemoryEngine` + 12% budget cap), `mcp_server.py` (`wiki_memory_recall` + upgraded `wiki_remember`/`wiki_forget` + instructions), `clients.py` `mode="memory"`, `console.py` `memory_mcp_enabled` + `__global__` CRUD + [tests/test_memory_kb_and_clients.py](file:///Users/wxk/Desktop/workspace/wiki-context/tests/test_memory_kb_and_clients.py)
- [x] **Phase 3 (P2)**: [src/wiki_context/memory_dream.py](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory_dream.py) (`wctx memory dream` sleep-time consolidation + `--dry-run`) + `compiler.py` Step 2.5 ACL-bucket partitioning & full-page merge fix + [tests/test_memory_dream_and_compile.py](file:///Users/wxk/Desktop/workspace/wiki-context/tests/test_memory_dream_and_compile.py)
- [x] **Phase 4 (P3)**: Console backend `/api/memory/{core,settings,lint,dream}` + Web UI memory center upgrade (`deploy/web/src/`) + rebuild `src/wiki_context/ui_dist/`
- [x] **Verification**: Run full `unittest` suite, `wctx memory serve --test`, `run_benchmark.py`, `run_hard_benchmark.py`, and `npm run typecheck && npm run build`

## Review & Verification Summary
- `PYTHONPATH=src python3 -m unittest discover -s tests -q`: **131/131 OK** (21.754s)
- `PYTHONPATH=src python3 -m wiki_context memory serve --test`: **OK** (tools=4, elapsed=16.13ms)
- `PYTHONPATH=src python3 examples/benchmark/run_benchmark.py`: **4/4 (100.0%) + 1/1 Guardrail** (median 4.98 ms)
- `PYTHONPATH=src python3 examples/benchmark/run_hard_benchmark.py`: **8/8 (100.0%) | MRR 0.917 | Guardrail 100.0% | HARD_COMPOSITE_SCORE=99.4**
- `cd deploy/web && npm run typecheck && npm run build`: **OK** (built `src/wiki_context/ui_dist/`)

---

## Previous Milestone: Phase 1 (v0.5.13) on `main` (Completed)
- [x] **Phase 1A–1D & Release `v0.5.13`**: Verified `121/121 OK`, `4/4 (100.0%) + 1/1 Guardrail`, `HARD_COMPOSITE_SCORE=99.4`, commit `97546d8` & tag `v0.5.13`.
