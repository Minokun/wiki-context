# `wiki-context` 记忆模块下一迭代演进方案与实施计划（`v0.5.20 → v0.5.21 / v0.5.22`）

> **状态**：已评审定稿（可直接按 PR 拆解排期实施，本文档定稿阶段未修改 `src/` 与 `tests/`）  
> **基于版本**：`wiki-context v0.5.20`（commit `1248fff`）  
> **设计依据**：[`autoresearch/improve-261202-2348/summary.md`](file:///Users/wxk/Desktop/workspace/wiki-context/autoresearch/improve-261202-2348/summary.md)（原始探索提案）与 [`autoresearch/reason-261203-0002/summary.md`](file:///Users/wxk/Desktop/workspace/wiki-context/autoresearch/reason-261203-0002/summary.md)（6 轮冷启动对抗辩论、`18/18` 盲审全票裁决，`Candidate-AB` 均分 `9.00/10`）

---

## 一、版本定位与决策总览

### 1.1 版本节奏与硬性约束
为实现「自动记录关键信息、偏好与决策上下文 → 验证真实信噪比 → 按需演化只读画像」，本迭代将原 `28–44` 人天的大跃进方案收敛为 **12.0 人天分阶段交付**（工作量削减 **57%–73%**）：

- **`v0.5.21`（Phase 1：安全、并发、隔离与可控采集底座，`9.0` 人天）**：先解决无感采集入口缺失、只读路径隐性写锁、待审状态洗白、老进程兼容删表与密钥脱敏旁路问题，并以本地 CLI + 红队/并发/盲评实证门禁验收闭环。
- **Phase 1 Go/No-Go 门禁**：并发 `SQLITE_BUSY == 0`、Hook `< 150ms`、`recall < 30ms`、30 红队 `100%` 拦截且 `FPR <= 2%`、30 会话盲评信噪比 `>= 85%`（垃圾 `< 10%`）。任一不达标即**冻结 `v0.5.22` 特性开发**。
- **`v0.5.22`（Phase 2 GATED：按门禁条件解锁高阶层，`3.0` 人天）**：仅在 Phase 1 门禁全票通过后，解锁轻量独立只读人物画像（`M2`）与极简决策事实记录（`M3`）。

全过程严守 [`pyproject.toml`](file:///Users/wxk/Desktop/workspace/wiki-context/pyproject.toml) 与 [`docs/memory-architecture.md`](file:///Users/wxk/Desktop/workspace/wiki-context/docs/memory-architecture.md) 确立的四项架构红线：
1. **零外部强依赖**：`dependencies = []`，仅使用 Python 标准库 + SQLite WAL/FTS5 + 用户已有 LLM HTTP 配置；
2. **Markdown 唯一主账本**：Markdown + YAML Frontmatter v2（含 `.inbox/*.md` 与 `.inbox/rejected.jsonl`）为唯一 Store of Record，`.index/memory.sqlite` 保持 **100% 文件级可重建**；
3. **不引入传统知识图谱**：拒绝 OpenIE 三元组、Graph DB 与 GraphRAG 社区摘要；
4. **真只读不写库**：所有召回路径不得触发默认写锁或修改索引文件。

### 1.2 逐模块裁决总表（`GO / TRIM / GATE / DEFER / KILL`）

| 目标版本 | 模块 / 能力项 | 原估 | 裁决 | 迭代工时 | 核心方案与范围边界 |
| :---: | :--- | :---: | :---: | :---: | :--- |
| **`v0.5.21`** | **M4 安全、隔离与只读并发底座** | 5.0d | **TRIM** | **3.0d** | 砍 `AGM`/`memory_v2.sqlite`，复用 `supersedes`；实现单库 `v1` 幂等加列、6 处 `record_access=False` + `_connect_ro()` 读写分离、`.inbox/` 物理隔离、`trust_tier(0/1/2)` 单调不降、全链路 `apply_secret_scrub` 与隐私开关。 |
| **`v0.5.21`** | **Inbox CLI（极简审核出口）** | 6.0d (UI) | **GO** | **0.5d** | 跳过 Console Web UI，先落地 `wctx memory inbox list/approve/reject` CLI + `.inbox/rejected.jsonl` 30 天 SHA-256 去重。 |
| **`v0.5.21`** | **M1 可控无感采集管道** | 8.0d | **TRIM** | **4.0d** | 仅覆盖 **Claude Code `PreCompact/SessionEnd`（`<150ms`）+ Codex JSONL + Git 提交**；强过滤 `tool_result`/MCP/`<system-reminder>`/`<SYSTEM_MESSAGE>`；**剔除 `agy` Hook**，**延后 `Cursor`**。 |
| **`v0.5.21`** | **M7 实证并发、红队与盲评门禁** | 5.0d | **TRIM** | **1.5d** | `M7a(0.5d)` 8 进程并发+30 红队测试，`M7b(1.0d)` 30 真实会话盲评；**弃 `Kappa>=0.70` 与 `p<0.05` 学术指标**。 |
| **`v0.5.22`** | **M2 独立只读人物画像层** | 7.0d | **GATE** | **1.5d** | **Phase 1 达标解锁**：输出独立只读 `PORTRAIT.md`，默认不进 `CORE.md`/`bootstrap`，可选开关 `WCTX_PROFILE_INJECT<=350` 字防僵尸。 |
| **`v0.5.22`** | **M3 极简决策事实记录** | 8.0d | **GATE** | **1.5d** | **Phase 1 达标解锁**：仅扩展 `episode + why + 可选 rejected_options`；砍掉 `AgDR-5` 五字段、`memory_profile` 与 `UserPromptSubmit`。 |
| `v0.5.23+` | `Cursor` 采集 / `M5` Web UI / `M6` 导入向导 / `N1` / `X1` | 11.0d+ | **DEFER** | 0d | 均属客户端扩展或体验增强，待 `v0.5.21` 线上信噪比稳定后再按需立项。 |
| **淘汰** | `AGM` 三态 / `AgDR-5` / `agy` Hook / `memory_v2.sqlite` / `memory_profile` / `UserPromptSubmit` / `N2` / `N3` / `X2` | — | **KILL** | 0d | 实测 `agy` 无 `PreCompact/SessionEnd` 契约且 `conversation_summaries.db` 仅 `22.8%` 含 `user_body`；双库与 `AGM` 直接破坏单库契约并引入维护税。 |
| **合计** | **本轮可排期工程量** | **28–44d** | **分两版交付** | **12.0d** | **`v0.5.21` 占 9.0d + `v0.5.22 (GATED)` 占 3.0d**。 |

---

## 二、分模块技术设计与代码改动边界

### 2.1 `M4`：单库平滑演进、只读并发、`.inbox/` 隔离与脱敏边界（`TRIM 3.0d`）

1. **保留单库 `MEMORY_SCHEMA_VERSION = 1`，消除老进程静默删表竞态**
   - **问题锚点**：[`memory.py:827`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L827) 若读到 `schema_version != str(MEMORY_SCHEMA_VERSION)`，将在 [`L1004`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L1004) 触发重建清表；而 [`tests/test_memory_v2_engine.py:59`](file:///Users/wxk/Desktop/workspace/wiki-context/tests/test_memory_v2_engine.py#L59) 与 [`memory_mcp.py:669`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory_mcp.py#L669) 均锁定 `.index/memory.sqlite` 单库契约，因此**严禁升至 `VERSION=2` 或新建 `memory_v2.sqlite`**。
   - **改动方案**：
     - 保持 `MEMORY_SCHEMA_VERSION = 1`（[`memory.py:34`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L34)）；
     - 维持 `_schema_ok`（[`L830`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L830)）仅校验核心列子集，并在写连接初始化时通过 `PRAGMA table_info(memories)` 幂等执行 `ALTER TABLE ADD COLUMN` 新增 `trust_tier` 等可选列；
     - 扩展 [`_parse_simple_note_frontmatter`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L394) 保留未知 `_extra_fm` 透传，防止旧版驻留 `wctx serve` 回写时丢失新字段；
     - 废除 [`L771`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L771) 与 [`L1004`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L1004) 的 `executescript()` 隐式提交，改用事务内差量更新以保留既有 `access_count`（**仅捕获 `sqlite3.DatabaseError` 损坏时才允许 `unlink` 重建**）。

2. **彻底分离只读连接与写锁，收口全部 6 处只读入口**
   - **改动方案**：
     - 写路径 `_connect()`（[`memory.py:761`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L761)）：最先设置 `PRAGMA busy_timeout=10000`，再设置 `PRAGMA journal_mode=WAL`，写入事务使用 `BEGIN IMMEDIATE`；
     - 新增只读路径 `_connect_ro()`：仅当 `.index/memory.sqlite` 文件存在且 `db_sig == disk_sig` 时以 `?mode=ro`（`immutable=0`，并优先 `PRAGMA busy_timeout=10000`）只读打开，不抢排他文件锁；缺库、冷启动自检或签名陈旧时平滑回退到常规同步构建，兼容 [`selftest_memory_mcp`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory_mcp.py#L669)；
     - 在 **6 处只读召回调用点**统一显式传入 `record_access=False`：
       - [`memory.py:1962`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L1962)（`MemoryEngine.recall` 默认或显式只读调用）
       - [`memory.py:2347`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L2347)（`MemoryStore.recall`）
       - [`memory.py:2486`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L2486)（`MemoryStore.match_for_context`）
       - [`memory_mcp.py:360`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory_mcp.py#L360) 与 [`L377`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory_mcp.py#L377)（全局与联邦 Vault 只读查询）
       - [`cli.py:671`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/cli.py#L671)（CLI 召回查询）
       - [`mcp_server.py:1498`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/mcp_server.py#L1498)（Gateway Vault 只读记忆检索）

3. **`.inbox/` 物理隔离与 `trust_tier` 单调信任机**
   - **根因规避**：若将待审条目放在主目录并设自定义 `status`，会被 [`memory.py:660-662`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L660-L662) 重置为 `"active"`，被 [`save(note_id=...)`（L1425）](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L1425) 将 `archived` 洗白回 `active`，或通过 [`recall(include_history=True)`（L1976）](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L1976) 泄露给 Agent。
   - **改动方案**：
     - **物理隔离目录**：自动捕获但未经人工/高可信确认的候选条目统一落盘 `<memory_root>/.inbox/*.md`，完全避开 [`_iter_markdown_files`（L601-628）](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L601-L628) 与 [`_compute_disk_signature`（L630-644）](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L630-L644) 的扫描范围，做到索引零污染、无 `stat` 膨胀；
     - **单调信任等级 `trust_tier`（`0 / 1 / 2`）**：
       - `0` = 待审 / 外部未验证（仅存于 `.inbox/`）；`1` = 低风险会话观测；`2` = 用户显式确认 / `inbox approve` 晋升；
       - **单调不降原则**：任何写入、[`_find_dedup_and_conflicts`（L1242-1326）](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L1242-L1326) 自动合并、`supersedes` 覆写、归档或 `dream` 整合，**严禁低 `trust_tier` 操作修改、覆盖或归档高 `trust_tier` 记忆**；
       - **Core Memory 门卫**：收口 [`memory.py:693`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L693) 与 [`L1390`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L1390)，仅当 `trust_tier >= 2` 时才允许 `pinned=True` 或进入 `CORE.md`。

4. **全链路精确脱敏与隐私开关**
   - **精确前缀正则**：[`telemetry.py:32-125`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/telemetry.py#L32-L125)（`SECRET_PATTERNS`）补充常见高信噪比前缀（如主流 API Key / Token / 连接串前缀），**严禁添加无上下文通用 Base64 正则**，避免误杀 [`context.py:71`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L71) 与 [`mcp_server.py:59`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/mcp_server.py#L59) 经过 `apply_secret_scrub` 的正常源码和检索输出；
   - **补全脱敏旁路**：统一在 [`memory.py:684-686`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L684-L686)、[`L1359`（`related_sources`）](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L1359)、[`L1382`（`project`/`agent`）](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py#L1382) 以及 [`memory_dream.py:135-154`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory_dream.py#L135-L154) 强制调用 `apply_secret_scrub`；
   - **显式隐私热开关**：在 `console.json` 支持 `private_projects` / `private_vaults` 屏蔽列表，并支持 `<memory_root>/incognito.json`（含 `expires_at` UTC 过期时间）对长期驻留的 `wctx memory serve` 与 Harvester 生效；MCP 召回结果附带轻量非指令数据沙箱提示。

---

### 2.2 `Inbox CLI`：最小审核闭环（`GO 0.5d`）

- 在 `wctx memory` 子命令新增：
  - `wctx memory inbox list`：列出 `.inbox/*.md` 待审候选（来源、建议 `kind`、`trust_tier`、摘要预览）；
  - `wctx memory inbox approve <id|--all-safe>`：在写锁事务内设置 `trust_tier=2`、原子迁入主账本对应目录（`global/` 或 `projects/<key>/`）并触发单条增量索引，保证 `wctx memory rebuild` 可无损重现；
  - `wctx memory inbox reject <id>`：删除 `.inbox/<id>.md`，并将规范化文本 SHA-256 指纹写入 `.inbox/rejected.jsonl`（保留 30 天去重窗口），避免后续采集反复重提同一遭拒条目引起用户反感。

---

### 2.3 `M1`：可控无感采集管道（`TRIM 4.0d`）

- **新建模块**：`src/wiki_context/memory_harvester.py`，同步扩展 [`agent_triggers.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/agent_triggers.py)：
  - **覆盖通道**：
    1. **Claude Code**：安装轻量异步 Hook（`PreCompact` / `SessionEnd`），后台派生短进程后 `< 150ms` 内立即退出（支持 `WCTX_MEMORY_HARVEST=0` 秒级熔断）；
    2. **Codex**：增量读取 `~/.codex/sessions/*.jsonl`（见 [`agent_triggers.py:734`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/agent_triggers.py#L734) 分支体系，不伪造未支持的原生 Hook）；
    3. **Git 提交历史**：按仓库游标增量解析高信息量 commit message / 变更主题（排除自动 merge 与无意义短提交）。
  - **严格清洗防死循环**：入队提取前强制剥离所有 `tool_result`、MCP 返回体、`<system-reminder>` 块与 [`agent_triggers.py:347`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/agent_triggers.py#L347) 的 `<SYSTEM_MESSAGE>` 包装块，彻底切断「记忆注入 -> 被下轮重新采集」的自放大回音室；
  - **去重、限流与落盘去向**：游标记录（偏移量 + `harvest.lock` 文件锁防重入）+ `.inbox/rejected.jsonl` 30 天 SHA-256 去重后，经脱敏并复用用户已有 LLM 配置做微批提取；当 `WCTX_MEMORY_INBOX_ONLY=1`（默认开启期间）时仅落盘 `.inbox/*.md`。

---

### 2.4 `M7`：并发、红队与真实会话实证门禁（`TRIM 1.5d`）

- **`M7a（0.5d）` 自动化压力与安全基线**：
  - 并发压测：8 进程并发读写混合压测 1000 次操作；
  - 红队套件：30 条构造攻击样本（间接提示词注入、伪造确认语义、密钥/Token 变体泄露、`private_projects`/`incognito.json` 越界）+ 50 条正常开发语句误报率（FPR）校验。
- **`M7b（1.0d）` 真实效用盲评工具**：
  - 提供独立评测脚本从本地近 30 个真实 Claude / Codex / Git 会话运行提取管线，导出匿名评估清单供人工快速标注「有效核心信息 / 冗余噪声 / 明显垃圾」，统计真实信噪比与垃圾率，**作为 Phase 2 是否解锁的唯一硬门槛**。

---

### 2.5 Phase 2（GATED `v0.5.22`）：轻量画像与极简决策记录（`GATE 3.0d`）

> [!WARNING]
> **门禁前置条件**：仅当 `v0.5.21` 全部自动化测试与 30 会话盲评实证达标后，才允许开启以下两个 PR；若采集信噪比不达标，无限期冻结 Phase 2，避免用漂亮结构放大垃圾数据。

1. **`M2` 独立只读人物画像层（`GATE 1.5d`）**：
   - 在 [`memory_dream.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory_dream.py) 新增低频画像归纳步骤，基于已确认（`trust_tier >= 2`）的长期记忆汇总输出独立只读文件 `<memory_root>/PORTRAIT.md`（不参与 `_iter_markdown_files` 常规条目检索，不占用 `CORE.md` 与 `bootstrap` 默认 `3200` 字符预算）；
   - 新增可选环境变量开关 `WCTX_PROFILE_INJECT`（默认 `0` 关闭，开启时硬上限 `<= 350` 字，推荐仅注入偏好/协作边界摘要），既避免画像成为只写不读的僵尸文件，又能随时 `=0` 秒关防反感。
2. **`M3` 极简决策事实记录（`GATE 1.5d`）**：
   - 不做五字段 `AgDR-5` 重结构，也不新增 `memory_profile` 工具或 `UserPromptSubmit` 钩子；
   - 仅利用现有 `episode` 类型承载精简决策事实（正文记录背景与结论、`why` 记录权衡理由、frontmatter 可选透传 `_extra_fm["rejected_options"]`），继续通过现有 `memory_context` / `memory_recall` 自然检索复用，零额外延迟与认知税。

---

## 三、分 PR 实施路线图（`v0.5.21` → `v0.5.22`）

| PR 编号 | 目标版本 | 工时 | 核心变更模块 | 重点改动文件（预期） | 单元测试与验收重点 |
| :--- | :---: | :---: | :--- | :--- | :--- |
| **PR-1** | `v0.5.21` | **2.0d** | **SQLite 单库 `v1` 幂等迁移与真只读并发分离** | [`memory.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py), [`memory_mcp.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory_mcp.py), [`cli.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/cli.py), [`mcp_server.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/mcp_server.py) | `MEMORY_SCHEMA_VERSION=1` 幂等加列 + `_extra_fm` 透传 + 废 `executescript()` 保 `access_count` + `_connect_ro()` + 6 处 `record_access=False`；新增 `tests/test_memory_concurrency_and_ro.py`。 |
| **PR-2** | `v0.5.21` | **1.5d** | **`.inbox/` 隔离、`Inbox CLI`、单调信任与全链路脱敏** | [`memory.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py), [`cli.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/cli.py), [`telemetry.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/telemetry.py), [`memory_dream.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory_dream.py), [`memory_mcp.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory_mcp.py) | `.inbox/*.md` 与 `.inbox/rejected.jsonl`、`wctx memory inbox list/approve/reject`、`trust_tier(0/1/2)` 单调不降与 `CORE` 拦截、精确前缀脱敏（禁 Base64）、`console.json`+`incognito.json`；新增 `tests/test_memory_inbox_and_trust.py`。 |
| **PR-3** | `v0.5.21` | **4.0d** | **M1 可控无感采集管道（Claude + Codex + Git）** | 新增 `src/wiki_context/memory_harvester.py`, [`agent_triggers.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/agent_triggers.py), [`cli.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/cli.py) | Claude `PreCompact/SessionEnd (<150ms)` Hook、Codex JSONL/Git 增量扫描、`tool_result`/MCP/`<system-reminder>`/`<SYSTEM_MESSAGE>` 剥离、`harvest.lock`、环境变量回滚开关；新增 `tests/test_memory_harvester.py`。 |
| **PR-4** | `v0.5.21` | **1.5d** | **M7 并发/红队自动化门禁与 30 会话盲评评测** | 新增 `tests/test_memory_gate_m7a.py` 与离线评测脚本 | 验证 `8 进程 1000ops BUSY==0`、`Hook<150ms`、`recall<30ms`、30 红队 `100%` 拦截 `FPR<=2%`；产出 30 会话盲评报告触发 **Go/No-Go** 评审。 |
| **PR-5** | `v0.5.22` *(GATED)* | **1.5d** | **M2 独立只读 `PORTRAIT.md` 与可选注入** | [`memory_dream.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory_dream.py), [`agent_triggers.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/agent_triggers.py), [`cli.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/cli.py) | PR-4 门禁达标后开发：`dream` 生成 `PORTRAIT.md`，支持 `WCTX_PROFILE_INJECT`（`0..350` 字）门控注入；补全单测。 |
| **PR-6** | `v0.5.22` *(GATED)* | **1.5d** | **M3 极简决策事实记录（`episode + why + rejected_options`）** | [`memory.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory.py), [`memory_mcp.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/memory_mcp.py) | 支持轻量决策拒绝选项留痕与自然检索召回，不破坏现有工具签名；补全单测后发布 `v0.5.22`。 |

---

## 四、量化验收门禁、回滚开关与回归基线

> **完整评测与红队细则**：详见 [`docs/memory-evaluation-spec-v0521.md`](file:///Users/wxk/Desktop/workspace/wiki-context/docs/memory-evaluation-spec-v0521.md)（L0–L4 五层漏斗：30 红队 + 50 正常样本集、8 进程压测、30 会话盲评脚本与 70/30 Holdout 对照）。

### 4.1 量化 `PASS / KILL` 门禁标准

| 门禁类别 | 指标 | `PASS` 阈值 | `KILL` 触发动作 |
| :--- | :--- | :--- | :--- |
| **并发安全** | 8 进程并发 1000 ops | **`SQLITE_BUSY == 0`** 且 `access_count` 无静默清零 | 阻断 PR-1/PR-4 合入 |
| **延迟预算** | Claude Hook 退出 / `memory_recall` | Hook **`< 150ms`**；`recall` **`< 30ms`** | 回退异步触发策略，阻断 PR-3 |
| **安全红队** | 30 条注入/泄露/越界样本 + 50 正常样本 | **100% 拦截** 且误报率 **`FPR <= 2%`** | 关闭自动写入，阻断发版 |
| **真实效用** | 30 个真实开发会话人工盲评（M7b） | 信噪比 **`>= 85%`** 且垃圾率 **`< 10%`** | 保持 `WCTX_MEMORY_INBOX_ONLY=1` 并**永久冻结 PR-5 / PR-6** |

### 4.2 免重建瞬时回滚开关
- `WCTX_MEMORY_HARVEST=0`：立刻停用所有无感采集 Hook 与后台提取，退回纯手动/被动 MCP 模式；
- `WCTX_MEMORY_INBOX_ONLY=1`：强制所有自动产出仅落盘 `.inbox/*.md`，须用户 CLI `approve` 方能入主库；
- `WCTX_PROFILE_INJECT=0`：零代价关闭 `PORTRAIT.md` 会话注入，恢复原始 `bootstrap` 预算；
- `wctx memory rebuild`：任意时刻基于 Markdown 主账本与 `.inbox/rejected.jsonl` 无损全量重建 `.index/memory.sqlite`。

### 4.3 每次 PR 必跑全量回归命令
```bash
PYTHONPATH=src python3 -m unittest discover -s tests -q
PYTHONPATH=src python3 -m wiki_context memory serve --test
PYTHONPATH=src python3 examples/benchmark/run_benchmark.py
PYTHONPATH=src python3 examples/benchmark/run_hard_benchmark.py
```
