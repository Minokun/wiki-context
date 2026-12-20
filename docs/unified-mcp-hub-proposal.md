# 统一多库 MCP 入口（`wiki-kb`）与独立记忆 MCP（`wiki-memory`）双入口技术架构方案

> **状态**：对抗评审定稿（`autoresearch/reason-261220-1035`，4 轮冷启动代码核验 + 3/3 独立盲审评委全票 **94.0 / 100**）  
> **评审记录**：[summary.md](../autoresearch/reason-261220-1035/summary.md) ｜ [lineage.md](../autoresearch/reason-261220-1035/lineage.md) ｜ [research-charter.md](../autoresearch/reason-261220-1035/research-charter.md)  
> **硬原则（用户拍板 A2）**：`wiki-kb` 严格只读、零记忆工具；`wiki-memory` 独占全部记忆与本地库级 Layer-4 `errata`/notes 读写改删。  
> **标注说明**：文中标 `*` 的数值为实现前估算或待压测校准初值，落地门禁须通过真实序列化测量与压测标定。

---

## 1. 背景与实测基线

当前 `wiki-context` 采用「**1 个知识库 = 1 个独立 MCP 服务 = 10 个工具**」的注册模式（[mcp_server.py](../src/wiki_context/mcp_server.py#L139-L458)、[console.py](../src/wiki_context/console.py#L4835-L4865)），库数量增多后出现三个结构性瓶颈：

- **上下文 `O(N)` 膨胀**：单库 `TOOLS_SPEC` 实测 **10 个工具 / 10,389 chars**（紧凑 JSON 9,921 chars），叠加领域画像与 `instructions`（[mcp_server.py](../src/wiki_context/mcp_server.py#L1022-L1106)）约 **3.8–4.2K tokens / 库**。17 库全接入达 **170 个工具、~65K tokens**（叠加 `wiki-memory` 后约 **~68–75K tokens**、**18 个常驻 stdio 进程**）。
- **触发层静默截断**：[agent_triggers.py](../src/wiki_context/agent_triggers.py#L36) 硬编码 `_MAX_VAULTS_IN_SNIPPET = 12`，第 13 个及之后的库在受管规则/Hook 中已被静默丢弃。
- **职责混杂与维护摩擦**：每个知识库重复挂载 `wiki_memory_recall` / `wiki_remember` / `wiki_forget`，与独立 `wiki-memory`（[memory_mcp.py](../src/wiki_context/memory_mcp.py#L91-L250)）功能重叠；每新增一个钉钉/ima/本地库都必须重写 6+ AI 客户端配置并重启会话。

---

## 2. 总体架构与硬边界

采用**双独立 stdio MCP 入口**，物理隔离只读知识检索与读写记忆中枢，不引入额外常驻守护进程，也不依赖 `wctx ui` 存活：

```mermaid
flowchart LR
    C["AI 客户端 (19种) + O(1) 触发层 (6种)"] -->|"stdio JSON-RPC"| KB["wiki-kb Hub (wctx hub serve, 严格只读)"]
    C -->|"stdio JSON-RPC"| MEM["wiki-memory (wctx memory serve, 读写)"]
    KB -->|"console.json / remotes.json 只读热重载"| REG["VaultRegistry (本地/钉钉/ima/远端)"]
    KB -->|"strict=True + resolve_local_principal"| CFG["VaultConfig (acl/sensitive/llm_egress)"]
    KB -->|"GlobalSQLiteBudget (64/32/8) + shrink_idle()"| LOC["不可变 HubVaultHandle (policy/index)"]
    LOC -.->|"read_only_errata_only=True 跳过 MemoryStore"| ERR["ReadOnlyVaultErrataReader (sql_sig/cache_sig + WAL安全)"]
    KB -->|"REST /v1/* 共享线程池(8) + 双重A2净化"| REM["远端 wctx gateway (/v1/vaults,context,search,read,list,visual)"]
    MEM -->|"WAL + file_lock"| GMEM["~/.wiki-context/memory (global/project/agent)"]
    MEM -->|"strict=True + 显式groups + 锁内全路径ACL"| LMEM["本地库 notes_dir/ (errata/insight/decision/glossary)"]
    LEG["Legacy 兼容层 (wctx serve --vault / wctx bridge / /mcp/vid)"] -.->|"并存不破坏"| LOC
```

| 维度 | `wiki-kb` Hub（新增） | `wiki-memory`（补齐库级能力） | Legacy（保留兼容） |
| --- | --- | --- | --- |
| 启动命令 | `wctx hub serve [--config-dir]` | `wctx memory serve [--config-dir]` | `wctx serve --vault` / `wctx bridge` / `/mcp/<vid>` |
| 权限边界 | **严格只读**（零写/删/记忆变更工具） | 全量读写改删（全局 + 本地库级） | 原状不变，灰度后不再默认全量铺开 |
| 覆盖范围 | 本地、钉钉/ima 同步库、远端 `/v1/*` | `global`/`project`/`agent` + 本地库级（远端返 `REMOTE_READONLY`） | 单库单入口 |
| 记忆融合 | 禁用 `MemoryBroker`/`MemoryStore`；仅内联授权未过期只读 `errata_pins`（远端同过 A2 净化） | 唯一记忆源；保留 `wiki-memory://digest`、`wiki-memory://core` | 仅单库 stdio 保留现有 broker |
| 进程形态 | 独立 stdio（不依赖 `wctx ui`） | 独立 stdio | 每库独立 stdio |

> 固定 `server_name` 为 `wiki-kb` 与 `wiki-memory`（避开既有库 ID `wiki`）；`http`/`bridge` 远端接入模式沿用 [console.py](../src/wiki_context/console.py#L4859) 原则，不挂载本机 `wiki-memory`。

---

## 3. 工具契约与 Token 预算

### 3.1 `wiki-kb` Hub 工具集（7 个严格只读工具）

全部工具固定声明 `annotations: {readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false}`；入口统一 `args.pop("user", None)`（对齐 [mcp_server.py](../src/wiki_context/mcp_server.py#L2169)），**绝不信任工具入参中的 `user`/`groups`**。移除 `wiki_route`（并入 `kb_context`）以及全部 `wiki_memory_*` / `wiki_remember` / `wiki_forget`。

| 工具名 | 必填参数 | 可选参数 | 返回契约与边界 |
| --- | --- | --- | --- |
| `kb_discover` | — | `query`, `kind` (`all\|local\|remote`), `include_sensitive` (`false`), `limit` (`20`, max `50`), `offset` | 库清单、确定性打分、域画像、`sensitive`、`vault_llm_egress`、`llm_egress`、`acl_restricted`、`stale`/`offline`、`isolated_vaults_count` 与总数 |
| `kb_context` | `question` | `vaults` (`string[]`, 省略=`auto`, max `4`), `focus_terms`, `expanded_terms`, `max_tokens` (`1000..8000`), `expand_hops` (`0\|1`), `omit_query` | 首选单次工具；返 `context_markdown`、`vaults`、各库 `wiki_hits`/`primary_hits`（内含带 `vault` 的 `errata_pins`）、`missing_concepts`、`boundary_notes`、`bridge_hints`、`partial_error`、`errata_pin_count`、`llm_egress`、`force_omit_query`、`sensitive`、`partial_errors`；**零** `standalone_notes` / `memory_hits` / `federated_memory_hits` / `global_memories` / `memory_covered_concepts` |
| `kb_search` | `vault`, `query` | `k` (`5`, max `20`), `kind` (`section\|page\|wiki`) | 单库精确 BM25/FTS5 词面探测；远端 `supports_search=false` 或 `404` 返 `REMOTE_UNSUPPORTED` |
| `kb_read` | `vault`, `source` | `mode` (`lines\|outline`), `start`, `end` (≤400 行), `page_num` (0-based) | 沙箱读取镜像/Wiki/目录；远端直走 `POST /v1/read` |
| `kb_list` | `vault` | `filter`, `sort_by` (`path\|recent`), `offset`, `limit` (`50`, max `200`) | 单库文档清单；远端走 `POST /v1/list`（老网关 `404` 返 `REMOTE_UNSUPPORTED`） |
| `kb_inspect_visual` | `vault`, `source` | `asset` | 返回 `text + image` 多模态块（原始图硬上限 `4MB`，[mcp_server.py](../src/wiki_context/mcp_server.py#L474)）；远端走 `POST /v1/visual` |
| `kb_status` | — | `vault` | 省略返健康状态、注册库数、`GlobalSQLiteBudget`、LRU、`_retired`、fd 估算与 `registry_warning`；指定返单库代次、`index_warning` / `policy_error` / `acl_restricted` 与只读 `errata_count`（**禁调** `memory_store.list_notes()`，[mcp_server.py](../src/wiki_context/mcp_server.py#L1684)） |

### 3.2 `wiki-memory` 补齐库级能力与 ACL 全路径闭环

1. **共享可信身份 `resolve_local_principal(cfg, config_dir)`**  
   [context.py](../src/wiki_context/context.py#L167-L171) 默认 `groups=("all",)` 会触发 `PrefixACLPolicy`（`:261-262, :288-289`）与 `compile_acl_filter`（`:335-336`）的 `admin_bypass`。新规则强制：
   - `uid` 仅认环境变量 `WCTX_USER` / `WIKI_USER` / `KB_USER` 非空且非 `local` / `anonymous`（禁用 [memory_mcp.py](../src/wiki_context/memory_mcp.py#L345-L351) 对 OS `USER` / `local` 的回退）；
   - `groups` 仅来自 `0600` `console.json["local_principals"][uid]` 或 env `WCTX_GROUPS`（逗号分隔、**拒隐式 `"all"`**；客户端同步严禁自动写入 `WCTX_GROUPS=all|admin`）；
   - 当 `cfg.acl_rules` 非空且无显式 `groups`（或 `uid` 为空）时构造 `Principal(uid or "anonymous", groups=())`：`wiki-kb` fail-closed 并压制 `errata_pins`，`wiki-memory` 显式库级操作直返 `ACL_GROUPS_REQUIRED`。
2. **统一门禁 `_check_vault_access(vault_id, cfg, *, write)`**  
   强制 `VaultConfig.load(path, strict=True)`（异常返 `POLICY_UNAVAILABLE`）；远端库读写均返 `REMOTE_READONLY`；默认联邦跳过所有 `sensitive`/私有/`acl_rules` 非空库。显式 `vault=<vid>` 时：敏感/私有库必须具备显式 `uid` **且** `WCTX_INTERNAL_MODEL=1`（否则 `SENSITIVE_GUARD_REQUIRED`）；含 `acl_rules` 库须具备显式 `groups`（否则 `ACL_GROUPS_REQUIRED`）。
3. **收紧 `MemoryStore.can_access_note()`（不误伤编译 Wiki）**  
   保留 `PrefixACLPolicy.public_wiki_without_sources=True` 默认值以免影响编译 Wiki 页，仅在 `can_access_note()`（[memory.py](../src/wiki_context/memory.py#L4860-L4869)）内对受控策略（`isinstance(policy, PrefixACLPolicy)` 且 `policy.group_rules or not policy.allow_when_unconfigured`）强制：
   - `not note.related_sources`：改调 `policy.can_access_source(principal, f"{self.cfg.notes_dir}/{note.file_path.name}")`，`deny: ["*"]` 或仅 `allow: ["sources/eng/*"]` 一律拒绝，仅显式 `allow: ["notes/*"]` 或无 `deny` 的 `allow: ["*"]` 放行；
   - `wiki_ref` 无有效溯源（`_wiki_page_sources(ref)` 为空，或经 [context.py](../src/wiki_context/context.py#L293-L296) 过滤后 `valid_refs` 为空）：禁继承 `public_wiki_without_sources=True`，改调 `policy.can_access_source(principal, ref)` fail-closed 校验；
   - [mcp_server.py](../src/wiki_context/mcp_server.py#L2024)、[memory.py](../src/wiki_context/memory.py#L4968) 与 `ReadOnlyVaultErrataReader` 共用同一收紧逻辑。
4. **`memory_save` 锁内全路径 ACL 闭环**  
   - `kind` 补齐 `insight` / `errata` / `decision` / `glossary`（[memory_mcp.py](../src/wiki_context/memory_mcp.py#L165)）；新增 `vault`、`related_sources`（校验存在性与读写 ACL）；保留 `is_incognito_active`。
   - 扩展 `MemoryStore.remember*`（[memory.py](../src/wiki_context/memory.py#L4871-L4944)）透传 `can_access_fn` 与写前目标校验 `can_write_sources_fn`（`norm_srcs=[]` 时校验 `f"{cfg.notes_dir}/_check.md"`），默认 `auto_supersede=False, guard_pinned_auto_supersede=True`。
   - `_find_dedup_and_conflicts()`（[memory.py](../src/wiki_context/memory.py#L2323-L2370)）跳过 `not can_access_fn(n)`，阻断越权笔记进入 `auto_merge`、`similar_existing` 与 `.conflicts.jsonl`。
   - 在现有 `file_lock` + `self._lock` 临界区内（[memory.py](../src/wiki_context/memory.py#L2934-L2935)）校验 `note_id` 与 `supersedes` 目标的 `can_access_fn`（越权统一抛 `ValueError(f"Memory note not found: {id}")` 防 TOCTOU 与存在性探测），并重验新 `u_srcs` 防编辑时清空 `related_sources` 或重挂越权源；`auto_merge` 与 `auto_supersede` 落盘前再断言 `can_access_fn`。
5. **`memory_forget`**：保留 `id`/`note_id`，新增 `vault`；`MemoryStore.update_status` → `MemoryEngine.update_status` 透传 `can_access_fn` 在现有锁内校验，缺失或越权统一映射 `Memory not found`。
6. **`memory_recall` 双分支收口与缓存失效**：`_vault_stores` LRU（`max=16, idle_ttl=600s`）以 `(vault_id, policy_key)` 建键并每次重验 `_check_vault_access`。显式 `vault=<vid>` 在 `req_ids`（[memory_mcp.py](../src/wiki_context/memory_mcp.py#L626-L675)）与检索（`:700-730`）双分支均绕过 `_iter_federated_vaults()`、忽略 `include_vaults=false` 与 `scope` 限制，解除 `6` 条截断（按 `min(limit, 50)` 返回并透出 `related_sources`）；默认联邦保持跳过受限库且截断 `6`。
7. **`memory_context`**：`registered_vaults` 增补 `kind`、`writable`、`isolated_reason`、`errata_count`（复用 `ReadOnlyVaultErrataReader`）。

### 3.3 Token 预算对比（按 ~3.0 chars/token 折算）

| 方案 | 工具数 | Schema 字符 / Token | Instructions + Digest | 17 库总计 | 100+ 库总计 | 进程数 |
| --- | --- | --- | --- | --- | --- | --- |
| 现状（per-vault + memory） | `10×N + 4` | `10,389×N`（含画像 ~3.8–4.2K tok/库）+ `6,940` | 每库重复 + `connect_instructions()` + `≤2,400` chars | 174 工具 / **~68–75K tok** | 1,004 工具 / **>380K tok** | `N + 1` |
| **新双入口（`wiki-kb` + `wiki-memory`）** | **7 + 4 = 11** | Hub `~3,800–4,500` chars（**~1.3–1.5K tok***）+ Memory `~7,600–8,400` chars（**~2.5–2.8K tok***） | Hub `~900–1,100` chars + Memory + digest `≤2,400`（~1.6K tok*） | **11 工具 / ~5.4–6.0K tok*** | **11 工具 / ~5.4–6.0K tok*** | **2** |

相对 17 库降幅 **>91%**，随库数恒定 `O(1)`（受管规则块另占固定 `~1.4–1.5K` chars，见 §7.2）。

---

## 4. 发现与跨库路由协议

### 4.1 `kb_discover` 确定性打分（零 LLM，权重待离线评测校准）

复用 `VaultConfig.domain_profile`（[config.py](../src/wiki_context/config.py#L82)）：精确命中 `id`/`name`（`+100`）、前缀/子串（`+60`）、`SequenceMatcher ≥ 0.72`（`+30×ratio`）；`entity_hints`（`+18`/词，上限 `54`）、`domain`/`manual_description`（`+10`/词，上限 `40`）、`query_tips`（`+4`/词），`exclusion_hint` 扣 `-20`；无画像退化为 `name` + `top_dirs_at_gen`。默认 `include_sensitive=false` 隔离 `sensitive=true`、`vault_llm_egress in {"only_local","forbid"}` 与未过护栏的库，仅返 `isolated_vaults_count`；离线远端保留缓存元数据并标 `status: "offline"`。

### 4.2 显式 `vaults` 与自动路由

- **显式 `vaults=[...]`**：精确 `id` → 规范化 `name` → 模糊候选；无精确命中且 `ratio >= 0.72` 候选 `≥2` 返 `400 AMBIGUOUS_VAULT` + 候选列表。单次上限 4 库（[gateway_ask.py](../src/wiki_context/gateway_ask.py#L898)），先过池互斥校验（§6.2）。
- **自动路由（缺省或 `["auto"]`）**：调 `kb_discover(include_sensitive=false)` 剔除受限/离线/策略阻断库；准入初值 `score >= τ_min (18)` 且 `score >= 0.55 * top_score`，最多 4 库；最高分 `< τ_min` 或候选空时**禁盲扫、禁回退敏感库**（消除旧回退风险），返 `route_status: "needs_selection"` + top-5 候选。

### 4.3 多库预算、无锁 `ContextPackEngine` 与双签名 `ReadOnlyVaultErrataReader`

- **Token 预算分配**：`B = clamp(max_tokens or 4800, 1000, 8000)`；单库全额给 `B`；多库（`k=2..4`）保底 `800`（[gateway_ask.py](../src/wiki_context/gateway_ask.py#L901)），余量 `B - 800*k` 按打分权重分配（显式无分均分，单库上限 `min(B, 2800)`），每库预留 `≤10%` 给 `errata_pins`。
- **无锁 `ContextPackEngine`**：新增 `read_only_errata_only: bool = False`、`errata_reader`、`vault_id: str = ""`，跳过 `MemoryStore`、`match_for_context()`、`federated_memory_fn`；强制清空 `standalone_notes` / `memory_hits` / `federated_memory_hits` / `memory_covered` / `memory_covered_concepts`，不渲染 `## 附加、` / `## 附加B、` 与 Section 3 `memory_covered` 行；`errata_pins` 补 `"vault": vault_id`，`memory_count` 仅计去重 `errata_pins`（另附 `errata_pin_count`）。
- **`ReadOnlyVaultErrataReader`（禁用 `MemoryEngine._connect_ro()`）**：直读 `<vault>/<notes_dir>/.index/memory.sqlite`，严格拆分双签名（零 schema 迁移，兼容存量库）：
  1. **`sql_sig` 与 `cache_sig`**：按 `flat_layout=True` 扫 `sorted(root_dir.glob("*.md"))`（跳符号链接与系统 Markdown 文件），一次 `stat()` 产出 `sql_sig = sha256("\n".join(f"{rel}:{mtime_ns}:{size}"))`（仅比对 `meta.last_sync_sig`）和 `cache_sig`（纳入 `(p.name, st_mtime_ns, st_size, st_ino)` 作进程内 LRU 键 `(vault_root, notes_dir, cache_sig)`，`max=64` 库，绝不缓存鉴权或过期态）。
  2. **WAL 安全判定**：若 `-wal` 或 `-journal` 存在且 `st_size > 0`（或 `stat()` 异常），跳过 SQLite 直走 `.md` frontmatter 只读解析；否则申请 `ERRATA_OPEN_CAP.acquire(timeout=0.05)`（超时亦落 `.md`），读前记录 db/wal `(mtime_ns, size, ino)` 六元组，以 `?mode=ro&immutable=1` 打开（**移除 `immutable=1` 下无效的 `timeout` 与 `PRAGMA busy_timeout`**），校验必需列及 `meta.last_sync_sig == sql_sig`，读后复核六元组未变才写入 LRU。
  3. **动态过期与 ACL**：按当前 `now_utc` 滤除过期条目；`cfg.acl_rules` 非空且 `not principal.groups` 时返 `[]`；否则用 §3.2 收紧后的 `can_access_note()` 逐条放行，投影 `{id, vault, text, author}`。

---

## 5. 进程模型、热加载与 SQLite 生命周期

- **无守护双进程**：`wctx hub serve` 使用 `stdin` 行读 + 共享线程池（`max_workers=8`）+ `write_lock` 串行写 stdout，`notifications/cancelled` 联动 `CancelToken`；只读直读 `console.json`/`remotes.json`，控制台未启动仍可用；支持 `WCTX_HUB_CONFIG_DIR`。
- **不可变 `HubVaultHandle` 与 `strict=True` Fail-Closed**：[config.py](../src/wiki_context/config.py#L51-L97) 新增 `llm_egress: str = ""` 与 `VaultConfig.load(path, *, strict: bool = False)`。`wiki-kb` / `wiki-memory` / `policy_key` 强制 `strict=True`：定位首个存在的 `vault.json` / `.vault.json` 后，遇 `PermissionError`、损坏 JSON、非法 `acl`、非 bool `sensitive`、非法 `llm_egress` 或非法目录路径即抛异常，严禁回退旧 LKG 或空配置。废除旧 `KBService` 可变属性，全量封装为不可变 `HubVaultHandle` 原子替换；仅纯索引故障保留 LKG 并标 `index_warning`。
- **全局 `GlobalSQLiteBudget` + `shrink_idle()`**：按启动 `soft_nofile = resource.getrlimit(RLIMIT_NOFILE)[0]` 分档，活跃、`Retired` 与加载窗口共享同一令牌池：

| 环境档位 (`RLIMIT_NOFILE`) | `GlobalSQLiteBudget`（活跃+排水） | `max_loaded_vaults` | `per_vault_read_pool` | `REMOTE_SOCKET_CAP` | `ERRATA_OPEN_CAP` | 含 `telemetry`(3)+审计(1)+余量(≤20) |
| --- | --- | --- | --- | --- | --- | --- |
| 常规（`≥512`） | **`64`**（48+16） | `max(1, min(cfg, 48))`（默认 `16`） | `max(1, min(4, 48 // n))`（默认 `3`） | `8` | `4` | **`≤100 fd`**（硬上限 `128`*） |
| 受限（`128..511`） | **`32`**（24+8） | `max(1, min(cfg, 24))`（默认 `16`） | `max(1, min(4, 24 // n))`（默认 `1`） | `4` | `2` | **`≤62 fd`** |
| 极低（`<128`） | **`8`**（告警启动） | `4` | `1` | `2` | `1` | **`≤35 fd`** |

  - `BM25Index._open_sqlite_con()` 须先获取 `GlobalSQLiteBudget.acquire(timeout=2.0)`；池空时先按 LRU 触发 `shrink_idle(0)`（仅关空闲连接、不置 `_closed`、不碰借出连接），真饱和超时抛 `IndexUnavailableError`。
  - 缓存封顶：[search.py](../src/wiki_context/search.py#L1003-L1007) 三缓存改 `OrderedDict` LRU（`4096`/`2048`/`2048`），`_source_stems` 限 `≤10000`，`_unit_cache_max_bytes` 封顶 `max(2MB, 256MB // max_loaded_vaults)`；Hub 共享 `ThreadPoolExecutor(8)`。

```mermaid
stateDiagram-v2
    [*] --> Cold : "注册表发现"
    Cold --> Active : "加载 (GlobalSQLiteBudget)"
    Active --> Reloading : "index_key 或 policy_key 变更"
    Reloading --> Active : "原子切换 (旧入全局 Retired)"
    Reloading --> Blocked : "strict=True 异常 / PermissionError (fail-closed)"
    Reloading --> Active : "仅纯索引故障保留 LKG (index_warning)"
    Blocked --> Active : "配置修复且校验通过"
    Active --> Retired : "LRU 淘汰 / 空闲>600s / 摘除"
    Blocked --> Retired : "立即摘除旧句柄"
    Retired --> Retired : "in_flight>0 仅 shrink_idle(0), 禁 close()"
    Retired --> Closed : "in_flight==0 且 age>=30s 或预算压力"
    Closed --> [*]
```

- **热路径与异常回退**：热读路径禁调 `wait_borrowed()`，仅退出 `finally` 等 `0.5s`；`console.json` 损坏保 LKG 并标 `registry_warning`；stdin EOF 触发 `CancelToken.cancel()`；[ops.py](../src/wiki_context/ops.py#L105) 子串识别改为正则 `r"\b(?:hub\s+|memory\s+)?serve\b"`。

---

## 6. 本地 + 远端联邦与安全隔离矩阵

### 6.1 远端 REST `/v1/*` 契约与双重 A2 净化

严禁代理 `/mcp/<vid>`（`slim_remote` 禁搜索、仅返 markdown 且白名单放行写工具）。抽离 `src/wiki_context/remote_client.py`（`RemoteHTTPError` 透传 `404`；限读：JSON `2MB`、`image/*` `4MB`、`/v1/visual` JSON base64 `6MB`）。

| Hub 工具 | 远端端点 | 网关现状与改动 | 超时 / 鉴权 / 降级 / A2 净化 |
| --- | --- | --- | --- |
| `kb_discover` | `GET /v1/vaults` | [gateway.py](../src/wiki_context/gateway.py#L873-L908) 接入 `svc.cfg.llm_egress`，新增回传 `vault_llm_egress`（与 `llm_egress` 并列） | `4s` 预检 + `15s` 缓存（`REMOTE_PROBE_TTL_SEC=15.0`） |
| `kb_context` | `POST /v1/context` | [gateway.py](../src/wiki_context/gateway.py#L1619-L1623) 新增 `errata_only: bool = False`，透传 `read_only_errata_only` + `vault_id` | `connect=3s, read=10s`；**Hub 强制执行 `_sanitize_remote_context_a2(resp, vid)`** |
| `kb_search` | `POST /v1/search` | 已有（[gateway.py](../src/wiki_context/gateway.py#L1196)） | 修复 [console.py](../src/wiki_context/console.py#L1236) 读 `cached_supports_search`；`False`/`404` 返 `REMOTE_UNSUPPORTED` |
| `kb_read` | `POST /v1/read` | 已有（[gateway.py](../src/wiki_context/gateway.py#L1195)） | `connect=3s, read=10s`，透传 `mode=outline`/`page_num`/`start..end` |
| `kb_list` | `POST /v1/list` | **新增**，纳入鉴权、`kb:context` scope 与 `can_access_vault` | `connect=3s, read=10s`；老网关 `404` 返 `REMOTE_UNSUPPORTED` |
| `kb_inspect_visual` | `POST /v1/visual` | **新增**（同上鉴权 + `max_concurrent_visual=2`，饱和返 `429`） | 首选 `image/*`（`≤4MB`）+ `X-WCTX-Visual-Meta`（`≤4KB` ASCII JSON），超限回落 `6MB` JSON；`read=35s`，可取消 `Popen` 断连即杀返 `499` |
| `kb_status` | `GET /v1/vaults` 摘要 | 已有 | 复用 `15s` 缓存或 `4s` 刷新 |

**`_sanitize_remote_context_a2(resp, vid)` 净化清单**：
1. 删除顶层 JSON 字段 `memory_hits`、`standalone_notes`、`federated_memory_hits`、`global_memories`、`memory_covered_concepts`；
2. 剥离 `## 附加、` / `## Operational Memory` / `## 附加B、` / `## Cross-Project Memory` 整段（[context.py](../src/wiki_context/context.py#L4216-L4248)）；
3. 仅在 Section 3（`## 三、` / `## 3.`）区间按行剔除中英文 `memory_covered` 提示行（`^- 💡 .*跨项目记忆 \[M#\]` 与 `^- 💡 .*cross-project memory \[M#\]`），绝不触碰 Sections 1/2 史料正文；
4. 为 `errata_pins` 补 `"vault": vid` 并重算 `memory_count = errata_pin_count`。

> 远端 `errata` 写入推迟至 P3（新增 `kb:note_write` scope 与 `POST /v1/notes`、`/v1/notes/archive`）。

### 6.2 `vault_llm_egress` / `effective_llm_egress` 分层与池互斥矩阵

抽取共享 `merge_llm_egress(*policies, vault_sensitive=False)`（等级 `forbid(3) > only_local(2) > undeclared(1) > allow(0)`，`vault_sensitive=True` 下限 `only_local`）与 `RESTRICTED_EGRESS = frozenset({"only_local", "forbid"})`，严格拆分 **`vault_llm_egress`**（仅库自身策略；老远端缺字段回退 `llm_egress`）与 **`effective_llm_egress`**（合并 `token_egress_policy`），全链路贯通 `gateway.py`、`gateway_ask.py`、`console.py`（落盘 `cached_vault_llm_egress` 与本地库校验、同名 `@alias` 互斥）和 `assistant_tools.py:validate_sensitive_pool_selection`。

| 选库组合（按库级 `vault_llm_egress` 判定） | 允许? | `force_omit_query` | 顶层 `llm_egress` |
| --- | --- | --- | --- |
| 本地普通 + 本地/远端普通（`allow`/`undeclared` 令牌） | ✅ | 按请求 | 最高等级（`undeclared > allow`） |
| 本地普通 + 本地/远端普通（**`only_local`/`forbid` 令牌**） | ✅（`200`） | **强制 `true`**（覆盖全部库） | **令牌等级**（`only_local`/`forbid`） |
| 本地 `sensitive` 或库级 `RESTRICTED_EGRESS` + 本地普通 | ✅ | **强制 `true`**（覆盖全部库） | 至少 `only_local`（含 `forbid` 则 `forbid`） |
| 本地 `sensitive` 或库级 `RESTRICTED_EGRESS` + 任意远端 | ❌ `403` | **强制 `true`** | `POOL_ISOLATION` 硬拒绝 |
| 远端 `sensitive` 或库级 `RESTRICTED_EGRESS` + 其他远端/本地 `sensitive` | ❌ `403` | **强制 `true`** | 严禁跨远端受限池混问 |
| 任一库或令牌含 `forbid`（单池合规） | ✅ | **强制 `true`** | **恒为 `"forbid"`** |

**双端脱敏**：`multi_vault_context()` 在 `403`/`200` 均显式回传 `llm_egress`/`force_omit_query`/`sensitive`（`403` 附 `code: "POOL_ISOLATION"`）；`omit_q` 联动 `body.omit_query`、`out.sensitive`、`out.force_omit_query`、`eff_egress in RESTRICTED_EGRESS`、`tok_pol in RESTRICTED_EGRESS` 及 `status == 403`，为 `true` 时将错误文本抹为 `REDACTED:<code>` 并清空 `hit_sources`。远端令牌仅从 `0600` `remotes.json` 内存读取；经网关转发验 `kb:remote_proxy`；路径沙箱沿用 [mcp_server.py](../src/wiki_context/mcp_server.py#L984) 与 `WCTX_VISUAL_IMAGE_HOSTS`。

---

## 7. 多客户端同步与 `O(1)` 触发层迁移

覆盖 [clients.py](../src/wiki_context/clients.py#L517) 全部 **19 个客户端**、Magpie 与 [agent_triggers.py](../src/wiki_context/agent_triggers.py#L920) 全部 **6 个触发器客户端**（`agy`, `claude`, `codex`, `cursor`, `dsh`, `hermes`）。

### 7.1 `mode="hub"` 同步、身份护栏与回滚

- **`clients.py`**：新增 `_is_hub_serve_args`、`_format_stdio_mode_args`、`explicit_kb_user()`（剔除 OS `USER`/`getpass`/`"local"`/`"anonymous"`），收口 `default_kb_user()` 与 JSON/Codex/DSH/Hermes/Magpie 全部发射解析分支；`mode in {"hub","memory"}` 仅在非空时写 `WCTX_USER`，**禁固化 OS `USER`、禁注入 `WCTX_INTERNAL_MODEL=1` 或 `WCTX_GROUPS=all|admin`**。`_is_wctx_entry` 识别 `"hub" "serve"`；`_patch_dsh_yaml` 在 `remove_unlisted_wctx=False` 时保留 `hub`；`discover_vaults_from_clients` 跳过 `hub`。
- **灰度开关与回滚**：`console.json` 新增 `client_mcp_topology: "hub" | "legacy"`（灰度期默认 `"legacy"`）；`build_desired_client_servers()` 在 `"hub"` 且 `mode in {"auto","stdio"}` 时固定产出 `wiki-kb` + 按开关产出 `wiki-memory`，同步改造 `console.py` 7 处调用点与 `cli.py:733`。`/api/clients/preview` 返回 `will_add`/`will_keep`/`will_remove` 并接入 [AccessPage.tsx](../deploy/web/src/pages/AccessPage.tsx)；`remove_unlisted_wctx=True` 清理旧条目但保留第三方 MCP。`http`/`bridge`、`wctx serve --vault`、`/mcp/<vid>` 零破坏；切回 `"legacy"` 重同步或恢复 `.wctx.bak` 即回滚。

### 7.2 触发层 3 态拓扑与空守卫修复

- **`_resolve_trigger_topology(desired_servers, config_dir)`**：`desired_servers is not None` 时含 `mode=="hub"` → `"hub"`，否则（纯 `http`/`bridge`/`stdio`/空/仅 `memory`）**强制 `"legacy"`**；仅 `desired_servers is None` 才读 `console.json["client_mcp_topology"]`。对纯 `http`/`bridge` 局部刷新传 `prefer_console_catalog=False`。
- **4 渲染器 `O(1)` 改造**：`collect_vault_summaries()` 跳过 `mode in {"memory","hub"}`（`_MAX_VAULTS_IN_SNIPPET = 12` 仅留 `legacy`）；`hub_on = (topology == "hub") and (has_hub_server or (desired_servers is None and catalog_counts["total"] > 0))`；三处空守卫（[agent_triggers.py](../src/wiki_context/agent_triggers.py#L220) 等）统一改为 `if not hub_on and not vaults and not mem_on: return ""`，确保关闭记忆时仍输出 `wiki-kb` 引导。
  1. `render_managed_rule_block()`：保留 `_MEMORY_ROUTING_RULE`（991 chars）+ 紧凑 `wiki-kb` 块，全开固定 `~1.4–1.5K` chars；
  2. `render_skill_markdown()`：`hub_on` 时去库名列举，改写为 `kb_discover` → `kb_context` → `kb_read` / `kb_inspect_visual`；
  3. `build_session_bootstrap()`：单行输出本地/远端/隔离库计数并改引 `kb_context`；
  4. `wctx hook dsh`：可选追加单行库计数。

---

## 8. 分期实施与验收门禁

| 阶段 | 模块改动清单 | 核心交付 | 预估人天* |
| --- | --- | --- | --- |
| **P0 只读 Hub 与记忆/ACL 闭环** | 新增 `kb_hub.py`；改 `config.py`、`context.py`、`search.py`、`memory.py`、`mcp_server.py`、`memory_mcp.py`、`cli.py` | 双入口、A2 硬分离、身份与全路径 ACL 闭环、WAL 安全双签名勘误、全局 FD 预算池 | **12.0d** |
| **P1 远端联邦与安全加固** | 新增 `remote_client.py`；改 `gateway.py`、`gateway_ask.py`、`console.py`、`assistant_tools.py`、`mcp_server.py`、`ops.py` | `/v1/*` 全工具联邦、双重 A2 净化（含 Section 3）、`merge_llm_egress` 贯通与双端脱敏 | **7.5d** |
| **P2 客户端迁移与门禁** | 改 `clients.py`、`console.py`、`agent_triggers.py`、`AccessPage.tsx`；测试与压测演练 | 19 客户端无损迁移、6 触发器 `O(1)` 改造、预览 diff、`hub <-> legacy` 回滚演练 | **6.0d** |
| **合计** | —（P3 独立里程碑：网关 `POST /v1/notes` & `/v1/notes/archive`、`kb:note_write`；`/v1/vaults` 只读计数） | — | **25.5d** |

### 验收门禁（阻断发布；标 `*` 为待评测/压测阈值）

1. **安全与单元测试**：
   - `wiki-kb` `tools/list` = 7 工具全 `readOnlyHint=true`，100+ 库双入口 schema `≤6.5K tok`*；
   - 本地 `sensitive=false, llm_egress="only_local"|"forbid"` 在 `/v1/vaults`、`/v1/capabilities`、`/v1/context`、`/v1/ask`、控制台启用校验与 `@alias` 全生效（`forbid` 阻断 `403 EGRESS_FORBIDDEN`+`omit_query=true`，`only_local` 与远端互斥 `403`）；普通远端配 `only_local` 令牌持久化 `cached_vault_llm_egress="allow"`，混问返 `200` + `force_omit_query=true` + 顶层保留令牌等级；
   - 存量 `memory.sqlite` 命中 `sql_sig` 快路径，非空 `-wal`/`-journal` 或 `chmod 555` 缺 `-shm` 无错退回 `.md`，同字节 inode 替换失效 `cache_sig`，读中变更不污染 LRU；
   - 模拟老远端返回 `memory_covered_concepts`、`## 附加、`、`## 附加B、` 及中英文 Section 3 `memory_covered` 行（Section 2 含“跨项目记忆”），净化后 JSON 与 Section 3 全清、Section 2 无损、`errata_pins[*].vault` 齐备；
   - ACL 库显式 `groups` 对 `related_sources=[]` 笔记及空/无斜杠溯源 `wiki_ref` 的读、改、清空 `related_sources`、`auto_merge`、`auto_supersede`、`memory_forget` 全拒；无显式 `groups` 时 `groups=()` fail-closed、`wiki-memory` 返 `ACL_GROUPS_REQUIRED`；`vault.json` 损坏/`PermissionError`/非法 `acl`/`llm_egress` 必抛异常且不回退 `.vault.json`。
2. **集成测试**：`wctx ui` 未启动时 `wiki-kb` 可用；改 `vault.json` `2s` 内生效；`memory_save(vault=..., kind="errata")` 即刻可见且过期消失；`memory_recall(vault=...)` 双分支解除 `6` 条截断；`/v1/visual` `4MB` 图与超 `4KB` 头自动回落 JSON（`≤6MB`），断连即杀 `pdftoppm`/`sips`；老网关 `404` 与 `cached_supports_search=false` 返 `REMOTE_UNSUPPORTED`；`403`/`omit_query=true` 双端零泄漏。
3. **压测（100+ 合成库，8 并发混合读 + 慢远端 15s）**：冷启动首响 `<300ms`*；常规档总 fd `≤128`*（`GlobalSQLiteBudget ≤64`）、受限档 `RLIMIT_NOFILE=256` 总 fd `≤64`；慢读持有 `Retired` 时 reaper 仅 `shrink_idle(0)` 零误抛，真饱和抛 `IndexUnavailableError`；缓存 `≤256MB`；本地 P95 `<150ms`*；取消后 `200ms`* 释放 socket。
4. **迁移与回滚**：`topology="hub"` + `memory_mcp_enabled=False` 下 4 渲染出口仍完整输出 `wiki-kb` 块；`hub` 宿主同步纯 `http`/`bridge` 不写入 `wiki-kb`/`wiki-memory`；19 客户端零 OS `USER` 回退、零 `WCTX_INTERNAL_MODEL=1`、零 `WCTX_GROUPS=all|admin`、必留 `.wctx.bak`；DSH `remove_unlisted_wctx=False` 保留 `hub`；`hub -> legacy -> hub` 往返一致且 `wctx serve --vault` / `/mcp/<vid>` 全绿。

---

## 9. 对抗评审轨迹与存量支线发现

| 轮次 | 盲审均分（AB / B / A） | 一致性 | 挖出并修复的核心阻塞缺陷 |
| --- | --- | --- | --- |
| R1 | **93.7** / 89.3 / 64.0 | 3/3 | 7 项：`ContextPackEngine` 误挂 `MemoryStore`、`wiki-memory` ACL/recall 缺陷、REST 吞 `404`、`llm_egress=forbid`、`BM25Index` 无上限建连、`clients.py` 格式分支、触发层预算与 hook 误述 |
| R2 | **93.0** / 87.0 / 67.7 | 3/3 | 7 项：`auto_merge`/`auto_supersede` 绕过 ACL、令牌策略影子覆盖、WAL `busy_timeout` 与过期勘误、FD 超算（`147>128`）、`PermissionError` 静默 LKG、`SKILL.md` 漏改、`/v1/visual` base64 撞限 |
| R3 | **94.0** / 89.7 / 67.3 | 3/3 | 6 项：`Principal(uid=...)` 隐式 `groups=("all",)` 绕过全部 ACL、`VaultConfig.load()` fail-open、受限令牌混问误拒 `403`、远端 `/v1/context` 漏净记忆字段、重载窗口超 FD 预算、关记忆误清 `wiki-kb` 触发器 |
| R4 | **94.0** / 87.0 / 68.7 | 3/3 | 4 项：本地 `llm_egress` 漏接 6 处网关/控制台位点、`sql_sig`/`cache_sig` 签名失配与 `immutable=1` 死超时、Section 3 `memory_covered` 泄漏、`public_wiki_without_sources=True` 放行无锚点笔记 |

### 附：超出本次范围的存量支线发现（建议独立建单）
1. **密钥擦除函数为空实现**：`telemetry.py:35, 38-41`、`mcp_server.py:87-90`、`memory_mcp.py:58-61`、`context.py:158-161`、`memory.py:215-217` 当前原样透传原文，且 `telemetry.py:250` 在 `omit_query=True` 时仍写入 `error_text`。
2. **Legacy `/mcp` `slim_remote` 白名单不一致**：`mcp_server.py:1068` 隐藏了 `wiki_remember`/`wiki_forget`，但 `:2392` `tools/call` 仍放行调用。
3. **存量单库 stdio `admin_bypass`**：`mcp_server.py:1112` 等 10 处默认构造带 `groups=("all",)` 的 `Principal`。
4. **网关探活读路径触发 SQLite 同步**：`gateway.py:819, 885, 952` 调用 `tool_status()` → `memory_store.list_notes()`。
5. **全局记忆路径 TOCTOU**：`memory_mcp.py:766-773, 845-847` 的 `_is_note_visible()` 校验位于锁外；`memory.py:3982, 4112` 另一条写入路径默认 `auto_supersede=True` 且缺 `can_access_note`。
