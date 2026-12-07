# Wiki-Context Unified Agent Memory v2 Architecture

`wiki-context` unifies **Knowledge Base (KB) retrieval** and **Agent Memory** on the same core philosophy: **human-readable Markdown as Store of Record + zero-dependency SQLite FTS5 as a rebuildable Search Index**.

---

## 1. Two-Tier Local Topology (Option A)

1. **Global & Cross-Project Agent Memory (`~/.wiki-context/memory/`, or `$WCTX_HOME/memory/`)**:
   - Served by dedicated MCP server `wctx memory serve` (registered as `wiki-memory`).
   - Directory layout:
     - `CORE.md`: Auto-generated summary of active `profile`, `preference`, `rule`, and `pinned` memories.
     - `global/`: `scope="global"` memories (`profile`, `preference`, `rule`, cross-project knowledge).
     - `projects/<slug>--<hash8>/`: `scope="project"` memories scoped to a repository/workspace (`_project.json` + `mem-*.md`).
     - `agents/<client>/`: `scope="agent"` memories scoped to a specific AI client (`agy`, `claude`, `cursor`, `codex`, etc.).
     - `.index/memory.sqlite`: WAL-mode SQLite FTS5 derived index (`<5 ms` incremental upsert, 100% rebuildable from `.md` files).
   - Supports optional read-only federation (`include_vaults=True`) across locally registered vaults' Layer-4 memories.

2. **Vault-Scoped Operational Memory & Errata (`<vault>/notes/` or `<vault>/记忆/`)**:
   - Served by `wctx serve --vault <path>` and surfaced inside `wiki_context`.
   - Uses the exact same `MemoryEngine` + `<vault>/<notes_dir>/.index/memory.sqlite`.
   - Preserves `PrefixACLPolicy` provenance inheritance via `related_sources` and 1-hop `📌 Errata Pins` onto both `[S#]` primary chunks and `[W#]` compiled Wiki pages.

---

## 2. Unified Markdown Frontmatter v2 Schema

Backward-compatible with v1 (`insight`, `decision`, `glossary`, `errata`):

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
author: "agy"
created_at: "2026-11-30T01:05:12Z"
updated_at: "2026-11-30T01:05:12Z"
valid_from: "2026-11-30T01:05:12Z"
valid_until: ""
expires_at: ""               # optional ISO-8601 TTL
supersedes: ""
superseded_by: ""
consolidated_into: ""
why: "Reason / user correction context"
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

---

## 3. Zero-Embedding High-Recall & Write Governance

1. **Core Memory Always-On Layer**: Query-less `memory_recall()` returns `pinned` / `profile` / `preference` / `rule` + current project active memories immediately.
2. **Write-Time Enrichment (`triggers`)**: Agents supply 3–8 colloquial aliases/scenarios in `triggers`, indexed in a `2.2x`-weighted FTS5 column using `search.py`'s bilingual code-preserving tokenizer (`tokenize` + `encode_fts_token`).
3. **Multi-Signal Ranking**:
   - Stage 1: FTS5 `AND` -> `OR` (`bm25(fts_memories, 0.0, 2.2, 2.0, 1.8, 1.2)`).
   - Stage 2: `BM25_Cov * ImportanceFactor * ScopeAffinity * RecencyDecay * Reinforcement` (using SQLite-only `access_count`).
4. **Write-Time Dedup & Conflict Hints (Zero-LLM)**:
   - Explicit `id` -> in-place update (`action="updated"`).
   - Explicit `supersedes` -> marks old note `status="superseded"` with `superseded_by` and `valid_until` (`action="superseded"`).
   - Auto-dedup in same `(scope, project, agent)`: normalized match or `jaccard >= 0.82` merges into existing note (`action="merged"`); moderate overlap (`0.35..0.82` or shared entity + same kind) saves the note and returns `similar_existing` so the calling Agent can supersede or forget stale items.

---

## 4. MCP Tool Contracts & Consolidation Lifecycle

- **`wctx memory serve` (`wiki-memory`)**: `memory_context`, `memory_recall`, `memory_save`, `memory_forget`.
- **Vault `wctx serve`**: `wiki_memory_recall` + upgraded `wiki_remember` / `wiki_forget` + `wiki_context` (with `[W#]` + `[S#]` Errata Pins and budgeted memory block).
- **Consolidation**:
  - `wctx memory lint`: zero-LLM TTL expiration, SQLite sync, duplicate clusters, thin-trigger check, and `CORE.md` rebuild.
  - `wctx memory dream`: optional LLM sleep-time consolidation (`--dry-run` supported) that enriches `triggers`/`entities`, merges duplicate fragments (`status="superseded"`, preserving `.md` audit trail), distills old `episode` notes, and surfaces conflicts.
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
3. **Passive-delivery guardrails**: only `trust_tier >= 2`; dominance gate (`top >= 12`, kept hits `>= 60%` of top,
   max 3) so generic lexical overlap (scores ~4–10) is never injected; other agents' `agent`-scoped notes,
   `private_projects` and incognito mode are excluded. Explicit `memory_recall` is unchanged and unrestricted.
4. **Trigger clients & DSH hard bootstrap**: [`agent_triggers.py`](../src/wiki_context/agent_triggers.py) also manages DeepSeek Harness
   (`~/.dsh/AGENTS.md` managed routing rule + Cordis ESM plugin `wiki-context-memory.mjs` invoking `wctx hook dsh` once per session to hard-inject confirmed Core + current-project memory into `<system-reminder>`).
5. **Resource subscriptions & upgrade reload**: `wiki-memory` exposes `wiki-memory://digest` and `wiki-memory://core` via MCP `resources/list`, `resources/read`, and `resources/subscribe` (`notifications/resources/updated` on writes and background disk-signature changes). Console startup runs `auto_reload_after_upgrade()` to bump hot-reloadable clients (DSH) and flags stale long-lived MCP processes in `wctx doctor` and the UI.
6. **DSH session harvesting**: [`memory_harvester.py`](../src/wiki_context/memory_harvester.py) incrementally parses `~/.dsh/sessions/**/session.v*.jsonl.zstd`, extracting only direct human utterances (`source.kind == "user"`, `delegationDepth == 0`) into `.inbox/`.

Tests: [`tests/test_memory_broker_delivery.py`](../tests/test_memory_broker_delivery.py).
