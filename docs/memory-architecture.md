# Wiki-Context Unified Agent Memory v2 Architecture (`v0.8.22+`)

`wiki-context` unifies **Knowledge Base (KB) retrieval** and **Agent Memory** on the same core philosophy: **human-readable Markdown as Store of Record + zero-dependency SQLite FTS5 as a rebuildable Search Index**.

---

## 1. Two-Tier Local Topology (Option A)

1. **Global & Cross-Project Agent Memory (`~/.wiki-context/memory/`, or `$WCTX_HOME/memory/`)**:
   - Served by dedicated MCP server `wctx memory serve` (registered as `wiki-memory`).
   - Directory layout:
     - `CORE.md`: Auto-generated summary of active confirmed (`trust_tier >= 2`) `profile`, `preference`, `rule`, and `pinned` memories.
     - `PORTRAIT.md`: Standalone read-only user portrait maintained via lock-protected delta-ops (isolated from `CORE.md` & SQLite via `_SYSTEM_MARKDOWN_FILES = {"CORE.md", "PORTRAIT.md"}`; see §8).
     - `global/`: `scope="global"` memories (`profile`, `preference`, `rule`, cross-project knowledge).
     - `projects/<slug>--<hash8>/`: `scope="project"` memories scoped to a repository/workspace (`_project.json` + `mem-*.md`).
     - `agents/<client>/`: `scope="agent"` memories scoped to a specific AI client (`agy`, `claude`, `cursor`, `codex`, etc.).
     - `.inbox/`: Physical quarantine for harvested / low-trust drafts pending review (`wctx memory inbox list|approve|reject`).
     - `.index/memory.sqlite`: WAL-mode SQLite FTS5 derived index (`MEMORY_SCHEMA_VERSION = 1`, `<5 ms` incremental upsert, 100% rebuildable from `.md` files).
     - `.index/portrait_state.json`: Derived SHA-256 manifest driving incremental `PORTRAIT.md` delta-ops.
   - Supports optional read-only federation (`include_vaults=True`) across locally registered vaults' Layer-4 memories.

2. **Vault-Scoped Operational Memory & Errata (`<vault>/notes/` or `<vault>/记忆/`)**:
   - Served by `wctx serve --vault <path>` and surfaced inside `wiki_context`.
   - Uses the exact same `MemoryEngine` + `<vault>/<notes_dir>/.index/memory.sqlite`.
   - Preserves `PrefixACLPolicy` provenance inheritance via `related_sources` and 1-hop `📌 Errata Pins` onto both `[S#]` primary chunks and `[W#]` compiled Wiki pages.

---

## 2. Unified Markdown Frontmatter v2 Schema

Backward-compatible with v1 (`insight`, `decision`, `glossary`, `errata`) and single-DB `MEMORY_SCHEMA_VERSION = 1` (new columns are added idempotently via `PRAGMA table_info` + `ALTER TABLE ADD COLUMN`, with promoted keys stripped from `extra_fm`):

```yaml
---
id: "mem-20261130-010512-a1b2c3"
kind: "preference"           # profile | preference | rule | reference | fact | procedure | episode | errata (+ v1: insight | decision | glossary)
scope: "global"              # global | project | agent | vault
project: ""                  # canonical project key (e.g. github.com/owner/repo)
agent: ""                    # client name when scope=agent
status: "active"             # active | superseded | consolidated | archived
pinned: true                 # true => prioritized in Core Memory
importance: 0.9              # 0.1..1.0
trust_tier: 2                # 0=untrusted | 1=observed | 2=confirmed (Core/Portrait/passive require >=2)
author: "agy"
created_at: "2026-11-30T01:05:12Z"
updated_at: "2026-11-30T01:05:12Z"
valid_from: "2026-11-30T01:05:12Z"
valid_until: ""              # set when superseded/consolidated/archived; cleared on reactivation
expires_at: ""               # optional ISO-8601 TTL
occurred_start: ""           # optional normalized +08:00 ISO-8601 event start (date-only -> 00:00:00+08:00)
occurred_end: ""             # optional normalized +08:00 ISO-8601 event end (date-only -> 23:59:59.999999+08:00)
supersedes: ""
superseded_by: ""
consolidated_into: ""
why: "Reason / user correction context"
rejected_options: []         # optional alternatives rejected (for episode/decision records)
proof_count: 2               # optional reinforcement count (1..16; omitted on disk when 1)
proof_refs:                  # deduplicated 12-char SHA-256 digests of session:<id> or <author>:<YYYY-MM-DD>
  - "a1b2c3d4e5f6"
  - "0f1e2d3c4b5a"
evolution:                   # inline compact lineage (newest <=2 entries, <=160 chars each)
  - "2026-12-20 ← mem-20261130-010512-a1b2c3: Previous wording before update"
triggers:                    # write-time colloquial aliases & scenarios for zero-embedding high recall
  - "输出风格"
  - "response format"
entities:
  - "formatting"
tags:
  - "style"
related_sources: []          # optional vault anchors (sources/... or wiki/...)
---

Self-contained memory body.
```

Promoted SQLite columns added idempotently to `memories`: `proof_count`, `proof_refs_json`, `evolution_json`, `occurred_start`, and `occurred_end`.

---

## 3. Zero-Embedding High-Recall & Write Governance

1. **Core Memory Always-On Layer**: Query-less `memory_recall()` returns confirmed `pinned` / `profile` / `preference` / `rule` + current project active memories immediately.
2. **Write-Time Enrichment (`triggers`)**: Agents supply 3–8 colloquial aliases/scenarios in `triggers`, indexed in a `2.2x`-weighted FTS5 column using `search.py`'s bilingual code-preserving tokenizer (`tokenize` + `encode_fts_token`).
3. **Multi-Signal Ranking**:
   - Stage 1: FTS5 `AND` -> `OR` (`bm25(fts_memories, 0.0, 2.2, 2.0, 1.8, 1.2)`), chunked via `id IN (<=500)` when explicit temporal filters narrow the pool.
   - Stage 2: `BM25_Cov * TriggerBonus * ImportanceFactor * ScopeAffinity * RecencyDecay * Reinforcement * DormantMult * TemporalMult` (using SQLite-only `access_count`).
   - Exact substring fallback and project-mention rescue run after floor filtering with tier-aware score capping so fallback hits never leapfrog real BM25 matches.
4. **Write-Time Dedup & Conflict Hints (Zero-LLM)**:
   - Explicit `id` -> in-place update (`action="updated"`).
   - Explicit `supersedes` -> marks old note `status="superseded"` with `superseded_by` and `valid_until` (`action="superseded"`).
   - Auto-dedup in same `(scope, project, agent)`: normalized match or `jaccard >= 0.82` merges into existing note (`action="merged"`), merging `proof_refs`/`proof_count`, `evolution`, and `occurred_*` spans; moderate overlap (`0.35..0.82` or shared entity + same kind) saves the note and returns `similar_existing` so the calling Agent can supersede or forget stale items.

---

## 4. MCP Tool Contracts & Consolidation Lifecycle

- **`wctx memory serve` (`wiki-memory`)**: `memory_context`, `memory_recall`, `memory_save`, `memory_forget`.
  - `memory_recall` supports `as_of`, `time_from`, `time_to`, `include_history`, `include_dormant`, `include_vaults`, and default-ON natural-language temporal scoring (emitting `temporal_hint` when a query contains a recognizable time cue).
  - `memory_save` accepts optional `occurred_start`, `occurred_end`, `session_id`, and `rejected_options`.
- **Vault `wctx serve`**: `wiki_memory_recall` + upgraded `wiki_remember` / `wiki_forget` + `wiki_context` (with `[W#]` + `[S#]` Errata Pins and budgeted memory block). See §9 for v0.8.22+ parity fields.
- **Consolidation**:
  - `wctx memory lint`: zero-LLM TTL expiration, project dormancy evaluation, SQLite sync, duplicate clusters, thin-trigger check, `inverted_occurred` check, and `CORE.md` rebuild.
  - `wctx memory dream`: optional LLM sleep-time consolidation (`--dry-run` supported) that preserves source language (ZH stays ZH, EN stays EN), enriches `triggers`/`entities`, merges duplicate fragments (`status="superseded"`, preserving `.md` audit trail), distills old `episode` notes, and surfaces conflicts.
  - `wctx memory portrait`: maintains standalone `PORTRAIT.md` via block-ID delta-ops (`--force`, `--dry-run`, `--no-llm`; see §8).
  - `wctx compile` Step 2.5: partitions vault notes by ACL provenance bucket and merges into topic-aligned Wiki pages without truncation or cross-ACL leakage.

---

## 5. Memory Broker Delivery ("Connect = Subscribe")

The memory store is a **broker**: any connected agent publishes (`memory_save`, harvester) and every
wiki-context MCP endpoint delivers to whichever AI client connects — reading needs no per-agent hook.

| Message-bus concept | wiki-context realization |
| :-- | :-- |
| Broker / topics | `~/.wiki-context/memory/` · scopes `global`, `project/<key>`, `agent/<client>` |
| Publish | `wiki-memory.memory_save`, `wctx memory save`, harvester (`.inbox/` → approve) |
| Retained message (delivered on subscribe) | Core Memory digest embedded in `wctx memory serve` `initialize` → `instructions` |
| Content-filtered subscription | `wiki_context` / `wiki_memory_recall` on local `wctx serve` fuse question-relevant memories |
| Pull by key | `memory_recall(query, scope="all", project=<workspace>)` |

1. **Retained digest on connect** ([`memory_broker.py`](../src/wiki_context/memory_broker.py), [`memory_mcp.py`](../src/wiki_context/memory_mcp.py)):
   `initialize` instructions = static usage rules + confirmed-tier (`trust_tier >= 2`) Core Memory (global rules /
   preferences / pinned) and, when the workspace is known (`roots[0]`, `WCTX_PROJECT`, or git `cwd`), the current project's
   pinned + recent memories (with reserved budget so global rules do not crowd out project memories).
   Budget: `WCTX_MCP_MEMORY_INJECT` (default `2400` chars, `0` disables, max `8000`).
   The digest is a connect-time snapshot. Long-lived shared servers (DeepSeek Harness starts MCP processes app-wide,
   outside the workspace) therefore resolve no project and rely on the session-start
   `memory_recall(project=<workspace>)` bootstrap for freshness.
2. **Query-time fusion** ([`mcp_server.py`](../src/wiki_context/mcp_server.py), [`context.py`](../src/wiki_context/context.py)):
   a local stdio vault server attaches a broker when `memory_mcp_enabled` is enabled (the default unless explicitly set to `false` in `console.json`) **and** the vault is registered in that
   console (`WCTX_FEDERATE_MEMORY=1|0` overrides both ways; unregistered / test vaults and the multi-user gateway never
   federate). `wiki_context` renders clearly relevant memories under `## 附加B、 跨项目记忆` as `[M#]`; the gap
   diagnosis keeps reporting missing **vault** documents and points at the covering `[M#]`. `wiki_memory_recall` returns
   broker hits under `global_memories` (`include_global=false` opts out). Both tools accept `project=<workspace path>`.
3. **Passive-delivery guardrails & default-ON syntactic fusion noise gate**: only `trust_tier >= 2`; dominance gate (`top >= 12`, kept hits `>= 60%` of top,
   max 3) so generic lexical overlap (scores ~4–10) is never injected; other agents' `agent`-scoped notes,
   `private_projects`, and incognito mode are excluded. Passive broker paths always pass `temporal_boost=False`.
   `MemoryBroker.fusion_lookup()` runs a **default-ON pure syntactic noise gate** (`WCTX_MEMORY_FUSION_NOISE_GATE`, enabled unless set to `0`/`false`/`no`/`off`) with no length floor: trivial acknowledgments (`ok`, `yes`, `no`, `thx`, `thanks`, `好的`, `收到`, `继续`, `行`, `嗯`), bare slash commands (`^/[a-zA-Z0-9_-]+$`), and bare URLs (`^https?://\S+$`) return `[]` immediately before invoking FTS5, while short technical queries (`TLS`, `502`, `OOM`) pass through unaffected.
4. **Trigger clients & DSH hard bootstrap**: [`agent_triggers.py`](../src/wiki_context/agent_triggers.py) also manages DeepSeek Harness
   (`~/.dsh/AGENTS.md` managed routing rule + Cordis ESM plugin `wiki-context-memory.mjs` invoking `wctx hook dsh` once per session to hard-inject confirmed Core + current-project memory into `<system-reminder>`).
5. **Resource subscriptions & upgrade reload**: `wiki-memory` exposes `wiki-memory://digest` and `wiki-memory://core` via MCP `resources/list`, `resources/read`, and `resources/subscribe` (`notifications/resources/updated` on writes and background disk-signature changes). Console startup runs `auto_reload_after_upgrade()` to bump hot-reloadable clients (DSH) and flags stale long-lived MCP processes in `wctx doctor` and the UI.
6. **DSH session harvesting**: [`memory_harvester.py`](../src/wiki_context/memory_harvester.py) incrementally parses `~/.dsh/sessions/**/session.v*.jsonl.zstd`, extracting only direct human utterances (`source.kind == "user"`, `delegationDepth == 0`) into `.inbox/`.

---

## 6. Bi-Temporal Recall & Bilingual NL Span Anchoring (`v0.8.22+`)

Implemented in [`memory_temporal.py`](../src/wiki_context/memory_temporal.py) and integrated into [`memory.py`](../src/wiki_context/memory.py) using pure Python stdlib on `Asia/Shanghai` (`+08:00`):

1. **Two orthogonal time axes**:
   - **Validity / version time (`valid_from` / `valid_until`)**: governs point-in-time replay via `as_of`. `valid_until` is set when a note transitions to `superseded`, `consolidated`, or `archived`, and cleared on reactivation.
   - **Event time (`occurred_start` / `occurred_end`)**: governs window overlap via `time_from` / `time_to` and NL temporal matching. Date-only strings normalize strictly (`start` → `00:00:00+08:00`, `end`/`point` → `23:59:59.999999+08:00`); non-zero microseconds are preserved verbatim. Sparse `occurred_end` never pairs with a later `valid_from`/`created_at`, inverted spans are rejected on strict writes (`lint_memory` reports `inverted_occurred`), and `merge_occurred_spans()` ignores undated fallback notes.
2. **Explicit window queries (`as_of`, `time_from`, `time_to`)**:
   - Reject inverted windows (`time_from > time_to`).
   - Disable NL soft boost when any explicit window parameter is passed, set floor to `0.0`, and pass chunked `allowed_ids` (`id IN (<=500)`) to FTS5 so filtered subsets stay fast and lossless.
   - `WCTX_MEMORY_AS_OF_STRICT=1` drops undated notes during explicit `time_from`/`time_to` queries (default `0` keeps fallback timestamps for backward compatibility). `WCTX_MEMORY_TEMPORAL=0` disables temporal filtering and NL boost.
3. **Default-ON bilingual (ZH/EN) NL temporal parsing**:
   - **Stage 1 noise masking**: replaces code spans, URLs, file paths, hex literals, numeric-context 4-digit years (`port 2026`, `2026端口`), and CJK non-temporal compounds with spaces using protective lookbehinds (e.g. `(?<![昨今明前])(?:天津|天线|天亮|天气|...)` protects `昨天亮屏故障`, and `(?<![本这上下])周报|周报(?!表)` protects `上周报表导出修复` while masking standalone `周报` / `月报` / `周期` / `目前` / `版本`).
   - **Stage 2 longest-span-first matching**: relative year+quarter (`去年Q2`, `last year's Q2`), explicit full dates (`2025年6月1日`, `2025-06-01`), explicit year+quarter (`2025Q3`, `Q3 2025`), explicit year+month, relative multi-unit spans (`近7天`, `最近两周`, `past 30 days`), named relative periods (`昨天`, `上周`, `上个月`, `本季度`, `去年`, `last month`), and marked explicit years (`2025年`, `in 2025`).
4. **Inner-edge-only offset-safe span stripping**:
   - `strip_query_temporal_span()` slices using exact `(start_idx, end_idx)` offsets and trims prepositions/particles (`from`, `in`, `on`, `during`, `for`, `of`, `since`, `at`, `的(?!确)`) **only** on edges bordering the removed span — preventing silent truncation of outer terms such as `前后端联调`, `左右声道`, `期间费用`, `的确`, `log in`, or `turn on`.
   - Falls back to the raw query if stripping leaves fewer than 2 non-space characters or if stripped FTS5 probing returns zero hits.
5. **Memoized temporal multipliers & span-end-anchored decay**:
   - `WCTX_MEMORY_TEMPORAL_BOOST` defaults **ON** (`True`; `0` disables). The CLI `--temporal-boost` flag and MCP schema property were removed so optimal behavior applies by default (explicit `temporal_boost` arguments passed by legacy callers remain accepted).
   - Memoized `_temporal_status()` applies conservative `1.35x` boost on matching spans and `0.85x` penalty on non-matching spans (`1.0x` otherwise), with matching spans granted the relaxed `0.012` recall floor.
   - For `episode`/`decision` notes with explicit `occurred_*`, `_recency_decay()` anchors on `occurred_end or occurred_start`. When an NL temporal span matches, decay anchors on `min(now, span_end)` with `floor=0.85` (centered on the validated `[0.75, 0.95]` plateau vs default `0.15`), eliminating cross-year age penalties on historical lookups while preserving mild intra-window recency ordering.
   - Validated on single-shot sealed holdout `memory-defaults-v1`: `composite_temporal_score` **`51.8833` → `100.0`** (`temporal_top1` **`0.40` → `1.00`**, `mrr` **`0.5942` → `1.00`**, `fusion_noise_clean` **`0.20` → `1.00`**, `trap_fp=0`, `p95=2.37 ms`).

---

## 7. Inline Evolution Trail & `proof_count` Reinforcement (`v0.8.22+`)

1. **`proof_count` & `proof_refs` (`WCTX_MEMORY_PROOF_COUNT`, default ON)**:
   - On creation/merge/save, computes a 12-char SHA-256 digest of `session:<session_id>` (when supplied) or `<author>:<YYYY-MM-DD>`.
   - Dedup merges deduplicate `proof_refs` (seeding legacy notes with `<author>:<created_day>`), cap at `MAX_PROOF_REFS = 16`, and maintain `proof_count = max(existing, len(proof_refs))` (omitted from YAML when `1`; rendered as `×{proof_count}` badge in the Console UI when `>= 2`).
2. **Inline `evolution` trail (`WCTX_MEMORY_EVOLUTION_TRAIL`, default ON)**:
   - On supersede, text-changing update, or merge, appends `YYYY-MM-DD ← <old_id>: <compact old text>` (retaining the newest `MAX_EVOLUTION_ENTRIES = 2`, truncated to `MAX_EVOLUTION_ENTRY_CHARS = 160`).
   - Gives callers and UI users immediate before/after provenance inline without joining archived `.md` files, while leaving full superseded files intact on disk for deep audit.

---

## 8. Lock-Protected Delta-Ops `PORTRAIT.md` (`v0.8.22+`)

Implemented in [`memory_dream.py`](../src/wiki_context/memory_dream.py) (global memory only; isolated from `CORE.md` and `memory.sqlite`):

1. **Inline Store of Record & Derived Manifest**:
   - Three structured sections (`Boundaries & Rules`, `Preferences`, `Working Style & Context`; max `8` bullets/section, `<=160` chars/bullet, `<=6` `eids`/bullet) plus `## Compact Summary` (`<=350` chars, `<!-- summary_eids=... -->`).
   - Every bullet carries a deterministic block ID and evidence citations inline (`<!-- blk:b-xxxxxxxx eids=mem-...,mem-... -->`); `.index/portrait_state.json` tracks `{ manifest: { note_id: sha256[:8] }, last_evaluated_at }` so unchanged portraits short-circuit with zero LLM calls and byte-identical output.
2. **Delta-Ops Update Protocol (`WCTX_PORTRAIT_DELTA_OPS`, default ON)**:
   - Candidate pool contains active, unexpired `trust_tier >= 2` notes sorted newest-first within kind/importance priority (`rule`, `profile`, `preference`, `episode`, others) — fixing oldest-first eviction.
   - Deterministic prune runs first (even under `--no-llm`), removing bullets/summary citations whose backing notes vanished, expired, or lost confirmation.
   - Dirty notes (batch size `24`, cited notes first) are sent with current blocks; LLM emits block-ID `add`/`update`/`remove` ops (capped at `24` in seed mode, `6` in delta mode), `noop_ids`, and optional `set_summary`. Unaddressed or clipped notes stay dirty for the next run.
   - HTML comment markers (`<!--`, `-->`) are stripped to a fixed point before slicing/rendering; `--no-llm` uses deterministic bullet synthesis and advances the manifest cleanly.
3. **Resurrection-Safe Dual-File + Note Disk CAS**:
   - Snapshots SHA-256 digests of every confirmed note *before* invoking the LLM.
   - Acquires `file_lock(engine._lock_path, blocking=True)` solely for verification and atomic writes (zero `engine.*` sync calls inside lock): verifies both `PORTRAIT.md` and `.index/portrait_state.json` match pre-call hashes AND every cited/batch note still exists, matches its SHA-256 digest, remains `active`, keeps `trust_tier >= 2`, and has not expired — returning `cas_conflict: true` with zero writes on concurrent edits.
4. **Injection Guard**: `read_portrait_summary()` reads only `## Compact Summary` (`<=350` chars) and strips HTML comments before heading splitting; connect injection requires `WCTX_PROFILE_INJECT` (default `0`, disabled).

---

## 9. Vault MCP & Console UI Parity (`v0.8.22+`)

1. **Vault MCP (`src/wiki_context/mcp_server.py`)**:
   - `wiki_memory_recall` exposes optional `as_of`, `time_from`, `time_to`, forwarding them to both vault `MemoryEngine.recall()` and global `MemoryBroker.recall()` (while keeping `temporal_boost=False` inside the broker for passive safety).
   - `wiki_remember` exposes optional `occurred_start`, `occurred_end`, and `session_id`, forwarding them to `MemoryEngine.save()`.
   - Returned memory objects include `proof_count`, `evolution`, `occurred_start`, and `occurred_end`.
2. **Console API (`src/wiki_context/console.py`) & Web UI (`MemoryPage.tsx`)**:
   - `GET /api/memory/list`: supports optional `as_of`, `time_from`, `time_to` query parameters; returns `proof_count` (default `1`), `evolution` (default `[]`), `occurred_start`, and `occurred_end` on every item.
   - `POST /api/memory/create` & `POST /api/memory/update`: accept optional `occurred_start` / `occurred_end` and return the normalized record including `proof_count` and `evolution`.
   - `GET /api/memory/portrait`: returns `{ exists, path, content, summary, updated_at, manifest }`.
   - `POST /api/memory/portrait`: accepts `{ force?, dry_run?, no_llm? }`, runs `generate_portrait(...)` under privacy/egress checks, and returns the report merged with fresh portrait content & metadata.
   - UI surfaces `×{proof_count}` badges (`>= 2`), event timestamps + editor inputs, collapsible evolution trails, temporal filter controls (`as_of`, `time_from`, `time_to` with reset), and a `PORTRAIT.md` panel rendered via `SafeMarkdownView` with actions for incremental update, force rebuild, and local `--no-llm` generation.

---

## 10. Privacy, Trust & LLM Credential Origin Guards

- **Real isolation boundary (no regex redaction illusion)**: `apply_secret_scrub`, `_default_memory_scrub`, and `scrub_secrets` are intentional verbatim passthroughs (preserved by unit tests). Memory security and anti-poisoning rely on structural boundaries: `trust_tier` (`0`/`1`/`2`, monotonic protection preventing lower tiers from modifying/superseding higher tiers), physical `.inbox/` quarantine, `incognito.json`, `private_projects`, `private_vaults`, and `PrefixACLPolicy`.
- **Exact LLM credential origin pinning**: before reusing `llm_secret.json["api_key"]` inside `resolve_console_llm_params()` or when callers override `base_url`, the runtime validates an exact `(scheme, host, port)` origin match so API keys cannot be sent to a different host, scheme, or port.
- **Vault-scoped LLM egress barrier**: `assert_vault_llm_allowed()` gates vault-scoped `dream_memory`, `autofill_memory`, and `enrich_memory` calls against vault `sensitive` / `llm_egress` policy (`allow`, `only_local`, `forbid`).
- **Incognito & private-project barriers**: `is_incognito_active` and `private_projects` exclude private projects from outbound LLM calls in `dream_memory` / `generate_portrait` and skip harvesting in `memory_harvester.py`.

---

## 11. Runtime Control Flags Reference

| Environment Variable | Default | Effect |
| :-- | :--: | :-- |
| `WCTX_MEMORY_TEMPORAL` | `1` | Enables bi-temporal filters & NL temporal recall (`0` disables) |
| `WCTX_MEMORY_TEMPORAL_BOOST` | `1` | Silent fallback for default-ON NL `1.35x`/`0.85x` boost & span-end decay |
| `WCTX_MEMORY_AS_OF_STRICT` | `0` | When `1`, excludes undated notes from explicit `time_from`/`time_to` queries |
| `WCTX_MEMORY_PROOF_COUNT` | `1` | Tracks deduplicated `proof_refs` and `proof_count` (`<=16`) |
| `WCTX_MEMORY_EVOLUTION_TRAIL` | `1` | Appends compact inline `evolution` lineage (`<=2` entries, `<=160` chars) |
| `WCTX_MEMORY_FUSION_NOISE_GATE` | `1` | Default-ON pure syntactic noise gate in `MemoryBroker.fusion_lookup()` |
| `WCTX_PORTRAIT_DELTA_OPS` | `1` | Incremental block-ID delta-ops + disk CAS for `PORTRAIT.md` |
| `WCTX_PROFILE_INJECT` | `0` | Optional `PORTRAIT.md` compact summary injection cap (`<=350` chars) |
| `WCTX_MCP_MEMORY_INJECT` | `2400` | Connect-time Core + project digest budget (`0` disables, max `8000`) |
| `WCTX_FEDERATE_MEMORY` | auto | Overrides console `memory_mcp_enabled` vault federation (`1` or `0`) |
| `WCTX_MEMORY_HARVEST` | `1` | Enables session harvesting (`0` disables) |
| `WCTX_MEMORY_INBOX_ONLY` | `1` | Quarantines harvested drafts in `.inbox/` until approved |

Tests: [`tests/test_memory_broker_delivery.py`](../tests/test_memory_broker_delivery.py), [`tests/test_memory_temporal.py`](../tests/test_memory_temporal.py), [`tests/test_memory_evolution_and_proof.py`](../tests/test_memory_evolution_and_proof.py), [`tests/test_memory_portrait_and_decisions.py`](../tests/test_memory_portrait_and_decisions.py), [`tests/test_memory_parity_and_privacy.py`](../tests/test_memory_parity_and_privacy.py).
