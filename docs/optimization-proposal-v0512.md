# wiki-context 问题诊断与优化演进方案（v0.5.12 → v0.6.x 评审修订定稿）

> **状态**：已评审定稿（Reviewed & Approved Architecture Spec — Rev 2，可直接排期编码）  
> **基于版本**：`wiki-context v0.5.11`（commit `fb755f5`，`110/110` 单元测试通过，`HARD_COMPOSITE_SCORE=99.4`，90 服务器 11,249 篇真实生产库热态 `38–80 ms`、侧车按页深读 `6.5 ms`）  
> **数据依据**：278 题跨三代模型严格配对实测（`qwen3.8-flash-Q4`、`deepseek-v4.1-flash [max]`、`kimi-k3.1-pro [high]` × `FRAMES / MultiHop-RAG / RAMDocs / NoLiMa-32K`）及 MultiHop-RAG 全量 2,255 题检索实测  
> **评审基线**：经 5 视角多专家代码级评审（Architect / Security / Performance / Reliability / Devil's Advocate）与二次独立代码复核（详见 [`autoresearch/predict-261126-1811/summary.md`](file:///Users/wxk/Desktop/workspace/wiki-context/autoresearch/predict-261126-1811/summary.md)），已消除全部 6 项 Critical 实施阻断项与 5 项深层实现陷阱（**本文档定稿阶段未改动 `src/` 核心代码**）。

---

## 一、评审摘要与决策总览（Executive Summary）

`v0.5.11` 上线并完成跨三代模型评测后，结论非常清晰：**核心确定性架构已达公开一流水准**——FRAMES 多跳 QA 配合 `deepseek-v4.1-flash (max)` / `kimi-k3.1-pro (high)` 分别达到 **`90.00%` / `93.75%`**（推理提速 1.7×–3.3×、0 超时）；MultiHop-RAG 全量检索 Docs Hits@10 **`99.20%`**、MAP@10 **`54.33%`**、MRR@10 **`79.91%`**；`null_query` 不可答防幻觉拒答率从闭卷的 **`0%–30%`** 飙升至 **`95%–100%`**。

与此同时，跨模型评测与代码级复核将演进工作清晰划分为三层：**⓪ 消除预算/缓存/ACL 技术债的阶段 0 地基重构**；**① 无需换底座模型即可在引擎侧修复的 P0 确定性增强**；**② 突破纯词法 BM25 与纯文本边界的可选扩展能力（P1–P3）**。

| 编号 | 优先级 | 问题现象（实证数据） | 复核确认根因 | 评审敲定技术方案 | 预期收益（验收目标） | 依赖变化 | 目标版本 |
| :--- | :---: | :--- | :--- | :--- | :--- | :---: | :---: |
| **Stage 0** | **前置** | `build()` 先选块后算预算、`docs_by_src` 重复全量构建、`also_at`/独立引擎脱敏存在历史债 | 选块与预算循环耦合；`KBSnapshot` 缺按 `source` 字典缓存；非 `KBService` 路径 `_scrub` 退化为恒等函数 | **预算前置核算 + `KBSnapshot.docs_by_src` 缓存 + ACL/脱敏基线加固** | 消除 P0 叠加超预算风险，单次 `build()` 省 ~2 ms 与重复内存分配 | 零依赖 | `v0.5.12` (PR-0) |
| **P0-1** | **P0** | MultiHop-RAG `comparison`（30–40%）与 `temporal`（25–55%）远低于闭卷 | `_window_block_safely` 窗裁或 `>130` 行多 chunk 切分使命中窗口 `shown_s` 越过文档头，丢失来源/发布日期/标准号 | **`bm25.sqlite` 独立 `doc_meta` 表（`schema_version ∈ {1,2}` 双读）+ `> 📄` 封闭白名单头吸顶透传**（`≤120` 字符，严守 `L<a>-L<b>` 不变量） | MultiHop `comparison` / `temporal` 验证冲击 **`≥70%`**（先经生产库字段命中率探测标定） | 零依赖 | `v0.5.12` |
| **P0-2** | **P0** | RAMDocs 上强模型 Direct（`58.3%–61.7%`, `0%–5%` 误信）反超 `+wctx`（`33.3%–38.3%`, `13.3%` 误信） | 真正裁剪瓶颈为 `dist_subj_toks`（`sc < top_sc*0.60`, `limit=1`）与 `_fold_into_picked`（`0.75` 误折 `"99"` vs `"199"`），而非单纯 `max_k=6` | **对称无损子集折叠（含超集原位升格）+ 短文档模式旁路 `dist_subj_toks` + 预算门控弹性上限 Top-12** | RAMDocs 实现相对 Direct 净胜（误信率 `≤5%`），且 H10 `HARD_COMPOSITE_SCORE ≥ 99.4` | 零依赖 | `v0.5.12` |
| **P0-3** | **P0** | 弱模型（如 `qwen3.8`）偶因缺口护栏过强而误拒可答题 | `_render_markdown` 未区分「全库真缺口」与「库内存在但本轮未入槽」；且全局 `tokens_df` 无 ACL 过滤、中文二元组存在跨文档假阳性 | **双通道分级护栏**：`missing_concepts` 契约不变（Tier A）；经 `P-02` ACL 短语探针或 `allow_all` 词表确认的未进槽概念写入 `boundary_notes`（Tier B，不出计数 `N`，受限态零 `tokens_df` 调用） | 保持 `null_query ≥ 95%`（含受限 ACL 场景），消除可答题误杀 | 零依赖 | `v0.5.12` |
| **P1-1** | **P1** | NoLiMa-32K 零词汇重叠首轮召回卡在 `17.9%–29.3%`（**命中即 100.0% 准确**） | 纯词法 FTS5 对无共用词隐喻有召回天花板；现 `search.py:1588` 纯语义分上限 `6.15` 会被 BM25 淘汰，且全量精确余弦需 `1.4–3.3 s` | **两级混合流水线**：脱离 `gen-<id>` 内容寻址向量库 + **均值中心化 1-bit 内存粗筛（~12 ms / 14.4 MB）+ Top-256 `float32` 按需精排（~4 ms）** + `semantic_slots=2` 保 BM25 主量纲 | 启用后 NoLiMa 首轮召回冲击 **`≥70%`**，热态增幅受控于 SLA 内，默认零开销 | **默认零依赖**（可选开关） | `v0.6.0` |
| **P2-1** | **P2** | 同名多实体混同、跨版本规范数值冲突靠在线单步推理兜底 | 消歧与版本更替台账未结构化沉淀进 L3 编译页 | **扩展 `compiler.py` 既有 `## 待核验与口径提示` 融合消歧/冲突表 + `wctx lint` 数值冲突 `warning` 扫描** | 企业多实体/多版本口径准确性提升，且不误伤 `lint` `ok` 门禁 | 零依赖 | `v0.6.x` |
| **P2-2** | **P2** | FRAMES 单轮任一金文档命中 **`93.8%–97.5%`**，但全部金文档同轮进槽仅 **`36.3%–42.5%`** | 首跳片段中的二跳桥接专名/双向链未显式提示给 Agent | **`route=complex` 块级轻量 `> 🔗` 桥接线索（≤3 实体，纳入 `overhead_reserve`）+ 可选 `expand_hops=1`** | 减少 Agent 检索往返轮数，提升复杂多跳首轮集齐率 | 零依赖 | `v0.6.x` |
| **P3-1** | **P3** | PDF 图表页、CAD 图纸、扫描表格缺结构化文字索引锚点 | `sync.py` 虽已有 `HttpVLMProvider` 尾追加机制，但缺 PDF `visual_pages` 精细开关与 VLM 输出脱敏 | **复用增强 `HttpVLMProvider`（不另造 `WCTX_VLM_CMD`）**：补齐 PDF `visual_pages` 配置（纳入签名）、死守尾追加不变量并强制脱敏 | 打通视觉/图纸混合检索 + `wiki_inspect_visual` 原图核验闭环 | 可选外部 VLM | `v0.6.x` |

---

## 二、v0.5.11 全量测评基线与逐项短板归因

### 1. 同题号 278 题三模型配对总览（`matched_ids_278.json`）

| 基准 & 指标 | `qwen3.8-flash-Q4`<br>(闭卷 / `+wctx`) | `deepseek-v4.1-flash (max)`<br>(闭卷 / `+wctx`) | `kimi-k3.1-pro (high)`<br>(闭卷 / `+wctx`) | 归因性质 |
| :--- | :---: | :---: | :---: | :--- |
| **FRAMES (`n=80`, 统一中立裁判)** | `40.00%` / **`71.25%`** *(10.53s)* | `66.25%` / **`90.00%`** *(75.3s→22.5s)* | `81.25%` / **`93.75%`** *(38.2s→31.5s)* | **引擎检索已达标**（`doc_any 93.8%–97.5%`）；强项保持，P2-2 可再压减检索轮次 |
| **MultiHop-RAG (`n=80`)**：综合 / 非时间题 | `56.25%` / **`60.00%`**<br>*(非时间 `56.7→70.0%`)* | `58.75%` / **`72.50%`**<br>*(非时间 `56.7→78.3%`)* | `65.00%` / **`68.75%`**<br>*(非时间 `66.7→75.0%`)* | `inf 100%` / `null 95%–100%` 表现极强；**`comp 20–40%` 与 `temp 30–55%` 为 P0-1 文档头裁剪丢失所致** |
| **RAMDocs (`n=60`)**：`all_gold_nw` / `误信率` | Direct `51.7%` / `25.0%`<br>wctx `36.7%` / `18.3%` | Direct **`58.3%`** / **`5.0%`**<br>wctx `33.3%` / `13.3%` | Direct **`61.7%`** / **`0.0%`**<br>wctx `38.3%` / `13.3%` | **P0-2**：`dist_subj_toks` 剪枝 + `0.75` 数值冲突误折叠 + Top-6 上限共同破坏多数共识 |
| **NoLiMa-32K (`n=58`)**：Raw 32K vs `+wctx` | `41.38%` / `34.48%`<br>*(召回 `29.3%`, 命中 Acc `100%`)* | **`94.83%`** / `35.71%`<br>*(n=56; 召回 `17.9%`, 命中 Acc `100%`)* | **`96.55%`** / `39.66%`<br>*(召回 `20.7%`, 命中 Acc `100%`)* | **P1-1**：纯词法检索对无共用词隐喻召回封顶 `~20–29%`；**命中即 100% 证明证据包构造质量完备** |

### 2. 代码级根因复核（Forensic Root Causes）

1. **P0-1 文档头丢失的双重触发路径**：
   - 在 MultiHop-RAG 语料中，原件经 [`sync.py:523–531`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/sync.py#L523-L531) 镜像化后，`L1–L7` 为转换器注入的外层 YAML frontmatter（`source / source_hash / converted_at / converter`），真实标题与 `- **Source:** TechCrunch`、`- **Published:** December 15, 2023...` 位于镜像 `L8–L14`。
   - **路径 A（单 chunk 预算窗裁）**：如 `doc-0033.md`（共 48 行、单 chunk，首块 `line_start == 8`），全文约 3,000 字符，而 [`_format_l2_blocks`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L2367-L2385) 单块配额通常在 `160–600` 字符，[`_window_block_safely`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L2433-L2440) 聚焦命中句（如 `L22–L40`）时将 `L8–L14` 裁出视野；
   - **路径 B（长文多 chunk 切分）**：超过 `TARGET_CHUNK_LINES=130` 的长文档（如 `doc-0244` 后半段 chunk `L132–L260`），子切片本身物理上不包含文档首部行与主标题。越严格遵守「仅凭 `[S#]` 原文作答」铁律的强模型（`kimi-k3.1-pro`、`deepseek-v4.1-flash`），在缺失发布时间/媒体来源时越老实地拒答。
2. **P0-2 强模型短集合反转的三重根因**：
   - RAMDocs 单题含 5–12 篇总计 ~3.2K 字符的高相似短新闻（含同名异体或真假冲突数字，如 `"99"` vs `"199"`）。代码复核证实，若仅将 `max_k` 从 `6` 调至 `16`，选中块数**恒定仍为 6**，真正卡点在于：
     1. [`context.py:1803–1829`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L1803-L1829) 的 `dist_subj_toks` 单主体守卫在 `route_mode == "fact"` 且 `top_sc >= 20.0` 时，直接淘汰 `sc < top_sc * 0.60` 的同主体兄弟文档，并在 `L1861` 将非首源 `limit` 锁死为 `1`；
     2. [`_fold_into_picked`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L1757-L1782) 使用 `min(|A|, |B|)` 作分母，模板化冲突短文（仅 `"99"` 与 `"199"` 不同）重合度高达 `0.9412`（即使阈值提至 `0.88` 仍会被误折并标注为 `Identical/near-duplicate copies`）；
     3. [`context.py:1276–1293`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L1276-L1293) 先跑 `_select_l2_with_elastic_cap` 后算 `l2_char_budget`，若盲目扩到 16 块，在默认 `2600` token（`4160` 字符）下 `16 × per_floor(160) = 2560 > l2_char_budget(1292)`，会引发严重预算溢出。
3. **P1-1 纯词法召回与现有混合通道瓶颈**：
   - NoLiMa-32K 故意绕开目标句全部实词，纯词法首轮召回封顶 `17.9%–29.3%`，但命中题端到端准确率达 **`100.0%`**。
   - 同时复核发现两项硬约束：① 纯 Python 对 150k units × 768d 做精确点积需 **`1.36–3.31 s`**（远超 `55 ms` SLA）；② 现有 [`search.py:1147–1153,1588`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/search.py#L1585-L1590) 将纯语义分算作 `sem_floor(3.2) + 180/(60+rank+1) ≤ 6.15`，面对常规 `15–30` 分的 BM25 噪声词命中会被 [`context.py:1798,1820`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L1798-L1829) 的 `min_ratio` 直接淘汰。

---

## 三、核心修复与优化技术方案（评审定稿设计）

### 阶段 0（前置地基 PR）：预算前置、快照字典缓存与安全债清理

在合入 P0 业务特性前，先以独立小 PR 完成以下零行为回归的地基加固：
1. **解除选块与预算的循环依赖（[`context.py:1275–1297`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L1275-L1297)）**：
   - 在调用 `_select_l2_with_elastic_cap` **之前**，基于 `plan.char_budget` 与 `len(selected_wiki)` 先行计算 `provisional_l2_budget`；
   - 将固定 `overhead_reserve = 220 + est_blocks * 140` 升级为按实际启用的块级 `>` 元信息行数（`also_at` / `visual_assets` / `other_matches` / `errata_pins` / 新增 `doc_meta` / `bridge_hints`）动态核算，并在 [`_format_l2_blocks`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L2367-L2385) 中把块级附加头计入 `text_lens`，补充单测断言总分配字符严格受控于预算上限。
2. **`KBSnapshot` 一次性派生字典缓存（[`mcp_server.py:373–403`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/mcp_server.py#L373-L403)、[`search.py:960`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/search.py#L960)）**：
   - 在 `KBSnapshot._ensure_docs_loaded` 中一次性构建并缓存 `docs_by_source: dict[str, dict]`（含 `source_hash`、`lines`、`visual_pages`），消除 [`context.py:2388,2709`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L2388) 每次 `build()` 重建两次全量字典的开销（实测省 `~2.0 ms/次`），同时为 P0-2 `source_hash` 判定与 P2-2 标题读取提供 `O(1)` 访问；
   - 将 `BM25Index._vocab_df_cache` 上限从 `50,000` 提至 `128,000`（覆盖 11,249 篇生产库 `59k–64k` 真实词表，消除冷满后锁内跳过写入）。
3. **既有脱敏与 ACL 边界补齐**：
   - [`context.py:983`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L983) 独立实例化 `ContextPackEngine` 时，默认 `scrub_fn` 接入 `apply_secret_scrub`（[`telemetry.py:137-138`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/telemetry.py#L137-L138)，仅测试显式注入 `scrub_fn` 时豁免）；`_render_markdown` 所有块级 `>` 元信息行统一经 `self._scrub` 输出；
   - [`context.py:2492–2497`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L2492-L2497) 的 `also_at` 副本列表、`context.py:2676` 的目录跳过计数，以及 [`mcp_server.py:1018–1019`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/mcp_server.py#L1018-L1019) 的 `tool_status.failed_sources`（并同步对齐 `failed_count`）补齐 `can_access_source` 过滤；
   - **全部 3 处** `index.tokens_df()` 调用点（[`context.py:1148–1150`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L1148-L1150)、[`1431–1434`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L1431-L1434)、[`2613`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L2613)）统一补齐 `acl_filter.allow_all` 门控，阻断中英文受限用户下的全库词频侧信道。
   - **动态拆分 `overhead_reserve` 与分配封顶校验**：将原固定的 `220 + est_blocks*140` 拆分为基础块头（`~75` 字符/块）+ 实际启用的 `>` 元信息行开销（防止 12 篇短文档在 `2600` 预算下被假想开销腰斩截断），并在 `_format_l2_blocks` 末尾补 proportional clamp 保证 `sum(allocs) <= total_budget`。

---

### P0-1：块头轻量文档元数据透传（`bm25.sqlite` 原子存储 + 双读兼容）

- **涉及文件与符号**：
  - [`src/wiki_context/indexer.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/indexer.py)、[`src/wiki_context/search.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/search.py)（`SCHEMA_VERSION = INDEX_SCHEMA_VERSION = 2`、`doc_meta` 表构建与惰性缓存读取）
  - [`src/wiki_context/context.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py)（[`_format_l2_blocks`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L2348-L2502) 与 [`_render_markdown`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L2736-L2876)）
- **方案设计**：
  1. **剥离转换器头后按封闭白名单提取（`≤120` 字符）**：
     - 在 `indexer.py` 解析镜像文件时，**先跳过 [`sync.py:523–531`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/sync.py#L523-L531) 注入的外层转换器 frontmatter**（绝不抓取 `source_hash` / `converted_at` / `converter`），仅扫描其后正文起始 `≤15` 行（含原 `.md` 史料可能自带的内层作者 YAML 头或紧随 `# 主标题` 的属性行）；
     - **严格封闭白名单键**（禁止任意自由键值模式匹配，压缩注入面）：仅提取标准化后的 `Source / Published / Effective / Author / Version / Standard` 字段，以及主标题 `Title`（截断 `≤60` 字符）；
     - 同步记录该批头字段在镜像原文件中的**真实 1-based 起止行号 `(meta_line_start, meta_line_end)`**（与 `indexer.py:101–102` 及 `wiki_read` 行号完全同源，严禁硬编码 `L1–L15` 或 `L8–L22`）。
  2. **`bm25.sqlite` 独立 `doc_meta` 表与 `{1, 2}` 同进程双读兼容（删除实时 `ml[:15]` 兜底）**：
     - 建表 `CREATE TABLE doc_meta (source TEXT PRIMARY KEY, meta_line_start INTEGER, meta_line_end INTEGER, title TEXT, fields_text TEXT)`，随 `bm25.sqlite` 同事务原子落盘；`refresh_wiki_fts_sqlite` 克隆底库时天然保留该表，且 `BM25Index` 对命中 `source` 做内存惰性点查缓存（6–12 次查询实测仅 `~0.07 ms`，冷启动 0 回归）；
     - 将 `SCHEMA_VERSION = INDEX_SCHEMA_VERSION` 升至 `2`：[`check_index_compatibility`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/search.py#L74-L106) 同进程兼容 `ver in {1, 2}`（继续拒绝 `ver=3` 等异构旧索引，**仅对 `ver == 2` 强制校验 `doc_meta` 表列**，`ver == 1` 或无 `doc_meta` 表的内存/旧索引静默返回空元数据），保证 90 服务器重启零中断；同时 [`indexer.py:491`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/indexer.py#L491) 因 `cur_meta.schema_version (1) != 2` 在下次 `sync/index` 时自动触发一次全量升级；
     - **彻底删除实时读取磁盘 `ml[:15]` 兜底**，杜绝磁盘未同步镜像与索引快照产生元数据/正文跨版本矛盾。
  3. **吸顶触发条件与严格隔离渲染（保护 `_walk_label` 不变量）**：
     - **精确去重触发**（注意 `sync.py` 镜像首块恒为 `line_start == 8` 而非 `1`，严禁用 `line_start > 1` 判据）：仅当 `plan.token_budget > 1500`（与 `other_matches` 窄预算阈值对齐）、**当前展示窗口起始行 `shown_s > meta_line_end`**，且对应字段值未出现在 `s["heading"] ∪ s["content"]` 中时输出；`Title` 仅在其核心词未出现在 `s["heading"] ∪ s["content"]` 时条件附带，整行硬上限 `≤120` 字符；
     - 渲染于 `### [S#]` 标题行下方、`s["content"]` 正文上方，经 `self._scrub` 脱敏并剥离 `\r` / `\n` / `>` / `[S` / `</wiki_context>` 控制序列：
       ```markdown
       ### [S1] sources/news/technology/doc-0033.md | L22-L45 (section L8-L55) | Read more: ...
       > 📄 文档头信息 (摘自本文 L8-L13，可据以比对来源/日期；数值与条款以正文为准): Title="News publisher..." | Source=TechCrunch | Published=2023-12-15
       （下文紧跟精确对应 L22-L45 的原始正文，一字不改）
       ```
- **上线前 90 生产库实测探测结果（11,257 篇中文库已验证）**：`has_title = 5,700 (50.6%)`、`has_std_in_head = 459 (4.1%)`、`has_inner_fm = 0`；跳过 7 行 YAML 后的高频有效中文键包括 `报告编号 (396)`、`时间 (342)`、`编号 (341)`、`文件编号 (267)`、`合同编号 (248)`、`日期 (188)`、`编制 (176)`、`签订时间 (128)`、`出厂日期 (117)`、`版本 (82)`——据此已精准映射进封闭白名单 `Standard / Published / Author / Version / Source`。

---

### P0-2：对称无损防误折叠 + 短文档模式选择旁路 + 预算门控弹性 Top-12

- **涉及文件与符号**：
  - [`src/wiki_context/context.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py)：[`_fold_into_picked`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L1757-L1782)、[`_select_l2_with_elastic_cap`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L1784-L1890)、[`build`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L1275-L1297)
  - [`src/wiki_context/indexer.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/indexer.py)：[`assign_duplicates`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/indexer.py#L215-L266)
- **方案设计（按真实因果优先级排序）**：
  1. **对称无损数值防误折叠 + 超集原位升格（兼顾 RAMDocs 冲突保留与 H10 `99.4` 不退化）**：
     - 通过 `KBSnapshot.docs_by_source` 向选块层 `O(1)` 传入 `doc_hash_by_src`（修复 `cand` 字典本身无 `source_hash` 字段的问题）：`source_hash` 完全一致的精准二进制副本无条件折叠；
     - 对跨源文本近似候选，保持 `min(|ctoks|, |pset|)` 分母并将重合度阈值从 `0.75` 提至 **`0.88`**，抽取共享函数（供运行期 `_fold_into_picked` 与索引期 `assign_duplicates` 共用；索引期在 `ingest_one_mirror` 阶段为文档预计算轻量数字槽集合传入 `assign_duplicates`，仅 `<=1%` 近似分支调用）：
       - 提取带正负号/小数/百分比/版本代号/紧邻量纲后缀的规范化数值槽集合 `N_a, N_b`；
       - **互斥冲突禁折**：若 `N_a \ N_b` 与 `N_b \ N_a` 均非空（如 RAMDocs `"99"` vs `"199"`、`"2022"` vs `"2023"`），或超集多出的数字与子集已有数字落入同一单位/属性上下文（如 `{99美元}` vs `{99美元, 199美元}`），**严禁折叠**；
       - **无损子集放行 + 超集升格**：当满足 `N_small ⊆ N_large` 且差集属不冲突补充信息（如 H10 中 `.docx` 比导出 `.md` 多出脚注 `-35C`）时允许折叠；**若后到的 `cand` 是已选 `picked` 的严格超集（例如 `.md` 因 `dl` 更短在 BM25 排第 1、含脚注与附图的 `.docx` 排第 2），将 `cand` 原位升格替换 `picked`，并把原 `picked["source"]` 移入 `_folded_sources`**，确保正文与视觉资产零丢失且 H10 稳定通过；
     - 将渲染文案从绝对化的 `Identical/near-duplicate copies` / `同内容副本亦见` 修正为 `Near-duplicate / derived copies` / `近似/衍生副本亦见`。
  2. **短文档模式旁路单主体剪枝（解锁 RAMDocs 第 2–N 篇证据）**：
     - 当 `short_doc_elastic_cap` 激活（去重前 Top-12 候选 `med_len <= 900`）时，在 `_select_l2_with_elastic_cap` 中关闭 `dist_subj_toks` 的 `sc < top_sc * 0.60` 硬截断（`L1827`）与非首源 `limit = 1` 锁死（`L1861`），保留基础 `min_ratio` 噪声底线，让同主题多篇独立短证据正常入围。
  3. **前置可负担性门控的 Top-12 弹性上限（否定 Top-16）**：
     - 默认弹性天花板定为 **`12`**（否定会击穿 `2600` 预算的 `16`），不引入脆弱的问题类型分类器，纯由前置数值约束驱动：
       `eff_max_k = min(12, max(target_l2_k, provisional_l2_budget // 160))`（仅当候选 `med_len <= 900` 且累计字符可容纳时上浮；例如无 Wiki 页的 RAMDocs 在 `2600` 预算下可放满 `10–12` 篇，含 2 篇 Wiki 页的常规 `2600` 预算自动收敛至 `≤9` 篇）。

---

### P0-3：双通道分级护栏（保契约、防中文二元组假阳性、零 ACL Oracle）

- **涉及文件与符号**：
  - [`src/wiki_context/context.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py)：[`build` (`P-02` 探针 `L1324–1374` & `L1431–1454`)](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L1324-L1454)、[`_detect_missing_concepts`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L2598-L2645)、[`_collect_boundary_notes`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L2647-L2734)、[`_render_markdown`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L2841-L2875)
- **方案设计**：
  1. **严守返回契约与 ACL 零侧信道红线**：
     - `tool_context` 返回字典中的 `missing_concepts: list[str]` **语义与类型保持 100% 向后兼容**（仅装入 Tier A 真缺口），Tier B 提示统一汇入现有 `boundary_notes: list[str]`（将 [`context.py:2734`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L2734) 硬上限从 `4` 提至 **`6`**，防止挤掉 `skipped_image_dirs` 告警）；
     - **严禁在任何提示中输出具体命中篇数 `N`**；
     - **受限态零全局词表访问**：当 `acl_filter.allow_all == False` 时，[`context.py:1431–1434`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L1431-L1434) 与 [`_detect_missing_concepts`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py#L2613) **彻底跳过 `index.tokens_df()`**（调用次数严格为 `0`：既根除无 ACL `vocab` 表的跨权限存在性 Oracle，又避免实时 `fts_units` 关联重算在 150k units 上高达 `~41.2 ms` 的延迟退化）。
  2. **防中文二元组跨文档假阳性的精确 Tier A / Tier B 分流**：
     - **关键陷阱规避**：中文 `tokenize()` 产出重叠二元组（如 `医疗保险`→`医疗/疗保/保险`），在万篇大库中各二元组极易分散出现于无关文档使 `all(df > 0)`；若直接用 `vocab` `df > 0` 将中文概念降为 Tier B，会击穿中文 `null_query` 拒答与标准号校验（如 `GB/T 49999`）。
     - **精确分流规则**：
       - 标准号（`_STRUCTURED_STD_RE`）、技术代号（`_TECH_CODE_RE`）与含数字概念：凡未在最终证据包中完整命中，一律维持严格匹配，不因单 token `df > 0` 降级；
       - **复用并扩展 `P-02` ACL 安全短语探针（`L1325–1370`，探测上限从 `[:2]` 扩至 `[:4]`）**：`probe_hits` 天然携带 `acl_filter` + `allowed_l2` 校验并执行 `_concept_present_in_text` 完整概念核验。核验位置置于 `pkey in seen_sel_keys` 跳过替换**之前**（保证「已选文档但概念被窗裁」的命中同样记入 `confirmed_in_vault_concepts`），且槽位替换阈值改用 `eff_max_k` 并同步复算动态预算。若某概念经 `probe_hits` **确证存在于当前用户有权访问的某篇文档中**，但受槽位上限或 `_window_block_safely` 窗裁影响最终未出现在 `combined_text` 内 → **精准归入 Tier B（`in_vault_unpacked`，即使在 `allow_all == False` 的多租户受限用户下亦 100% 安全生效！）**；
       - 在 `allow_all == True` 下，对纯字母非代号英文概念：若 `any(df == 0)` 归入 **Tier A（`missing_concepts`）**；若 `all(df > 0)` 且未进 `combined_text`，不再如 `v0.5.11` 静默丢弃，而是归入 **Tier B**。
  3. **柔和化 Tier B 与底部规则文案（消除弱模型误拒答）**：
     - **Tier A（`missing_concepts`）**：保持现有 `⚠️ 缺词预警 / Missing-Concept Alert` 强止损措辞；
     - **Tier B（写入 `boundary_notes`，`sensitive=true` 库仅输出纯中性截断说明）**：*「概念『X』在可见知识库中存在相关记录，但受单轮预算限制未完整进槽；如需核实可调用 `wiki_search` / `wiki_read` 进一步查证，勿仅因本轮未展示而直接断定库内无资料。」*

---

### P1-1：零依赖两级语义混合检索侧路（1-bit 内存粗筛 + `float32` 按需精排）

- **涉及文件与符号**：
  - [`src/wiki_context/search.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/search.py)、[`src/wiki_context/context.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py)、新增可选模块 `src/wiki_context/semantic.py`（100% Python 标准库）、[`src/wiki_context/net.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/net.py)
- **方案设计**：
  1. **严格默认关闭与零污染保证**：默认 `vault.json` 不建向量库、不发网络请求、热路径 `0 ms` 附加开销。
  2. **脱离 `gen-<id>` 的无路径内容寻址存储（根治代际误删与 ACL 漂移）**：
     - 向量缓存独立存放于 `mirrors/.embeddings/<model_slug>-<dim>.sqlite`（**不放入 `gen-<id>/`**，从而免疫 `wiki_only_refresh` 未拷贝与 `KEEP_GENERATIONS=2` 代际清理）；
     - 库内**仅存储纯内容映射** `(chunk_hash BLOB PRIMARY KEY, vec_f32 BLOB, vec_1bit BLOB)` 及 `meta` 表中的语料均值向量 $\mu$（`corpus_mean_f32`），**绝不存储任何 `source` 路径或权限位**；
     - 建索引时在当前代 `gen-<id>/bm25.sqlite` 写入轻量映射表 `unit_chunk_map(uid INTEGER PRIMARY KEY, chunk_hash BLOB)`；`current.json` 记录激活的 `{model, dim}` 指纹（维度或模型不匹配时硬降级为纯 BM25，并在 `tool_status` 与返回元数据 `hybrid.state` 中显式可观测）。由于所有 `uid -> source` 解析与 ACL 判定均实时走当前代 `units.source` + `ACLFilter`，修改 `vault.json` 的 `acl_rules` **秒级热生效、零 ACL 漂移、零重建停机**。
  3. **两级纯标准库检索流水线（实测热态 `~16 ms`，稳进 `55 ms` SLA）**：
     - **第一级（均值中心化 1-bit 内存粗筛）**：离线对 `v - μ` 二值化为紧凑 `bytes`（150k units × 768bit 常驻内存仅 **`~14.4 MB`**）；在线查询时，**先按当前代 `ACLFilter` 过滤可见 `uid`**，再通过 Python 3.11 原生 C 实现的 `int.from_bytes(...) ^ q_bits` + `.bit_count()` 扫描可见集合取 Top-256（150k 全扫实测 **`~12.1 ms`**）；
     - **第二级（Top-256 按需精排）**：仅按 Top-256 的 `chunk_hash` 从 `.embeddings/*.sqlite` 批量读取 256 条 `float32` 向量做精确余弦重排取 Top-32（热态实测 **`~3.9 ms`**；若清页缓存冷态压测超出预算，可无缝切换为同表 `int8` 紧凑列精排，冷读体积再降 `4×`）。
  4. **保 BM25 主量纲融合 + 独立语义保留槽位（避免击穿 4 处绝对分阈值门）**：
     - **严禁将全局分数改为 `0.016` 量级的纯 rank-RRF**（否则会击穿 `context.py` 中 `L1225 / L1305 / L1803 / L2687` 四处基于 BM25 分数幅度的业务阈值门），亦不依赖对零词面重叠恒为 `0` 的纯乘性增益；
     - **双轨融合机制**：① 词法与语义双命中块保持 BM25 原量纲并叠加有界温和增益；② 对 BM25 为 `0` 的**纯语义高置信命中**（余弦超过标定阈值），在 `_select_l2_with_elastic_cap` 中开辟最多 **`semantic_slots = 2`** 个独立保留槽位（置于 `_fold_into_picked` 去重之后，旁路 `min_ratio` 与 `dist_subj_toks` 词面排斥），直通解决 NoLiMa-32K 零词汇重叠召回。
  5. **网络安全、敏感库隔离与快速熔断**：
     - Embedding HTTP 客户端与既有 [`HttpCandidateBackend`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/search.py#L356-L403) 统一强制接入 [`net.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/net.py#L309-L342)（`validate_llm_base_url` 防内网 SSRF、响应体积上限、`ssl_context`、禁止重定向跨源泄露 Bearer Token）；
     - 当 `vault.json` 标记 `sensitive=true` 时，禁止向非本地/未显式授权（`WCTX_INTERNAL_MODEL=1`）端点外发文本或 Query；
     - 在线单次 Embedding 请求超时收紧至 **`150–250 ms`**（禁用会翻倍耗时的二次重试），连续失败触发短时熔断器静默退回纯 BM25，每轮 `build()` 最多调用 1 次候选后端。

---

### P2-1：L3 编译层实体消歧与跨版本冲突台账（合并既有区块 + 非破坏性 Lint）

- **涉及文件与符号**：
  - [`src/wiki_context/compiler.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/compiler.py)（`L1621, L1635, L1667`）、[`src/wiki_context/lint.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/lint.py)（`L149–156`）
- **方案设计**：
  1. **合并升级而非重复叠床**：不另起与现有结构冲突的新二级标题，而是将 [`compiler.py:1621,1667`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/compiler.py#L1621-L1667) 既有的 `## 待核验与口径提示`（英文 `## Caveats`）规范化扩展为承载「同名实体区分属性（所属机构/年份/型号 + `sources/` 路径）」与「跨版本/跨文件数值冲突紧凑对照表（适用版本 / 生效日期 / 原件出处 / 状态）」，严守总字数预算；
  2. **`wctx lint` 严格归入 `warnings`**：[`lint.py:151`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/lint.py#L151) 定义 `ok = len(errors) == 0`；跨页同指标数值差异/废止引用静态扫描**严禁写入 `errors`**，一律输出至 `warnings`（附 `vault.json` 忽略白名单），确保正常业务演进绝不误打红 CI 门禁。

---

### P2-2：多跳桥接实体线索提示（预算受控 + 缓存复用）

- **涉及文件与符号**：
  - [`src/wiki_context/context.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/context.py)（`_format_l2_blocks` / `_render_markdown`）
- **方案设计**：
  - 当 `route == "complex"` 且 `plan.token_budget > 1800` 时，从 `[S1]–[S3]` 已展示正文/标题中提取原始 Query 未提及的高区分度专名、标准编号或 `[[Wiki双向链]]`（最多 `≤3` 个，总长 `≤100` 字符，计入动态 `overhead_reserve` 并过 `self._scrub`）：
    `> 🔗 关联桥接线索: [[...]] / ...（如需二跳证据可据此检索）`
  - 可选参数 `expand_hops=1` 保持**默认关闭**；显式开启时限最多 1 轮、`≤3` 个桥接实体，且直接复用 `KBSnapshot.docs_by_source` 与已解码单元缓存，禁止二次全量初始化。

---

### P3-1：多模态视觉页离线摘要增强（复用 `HttpVLMProvider`，不新增 `WCTX_VLM_CMD`）

- **涉及文件与符号**：
  - [`src/wiki_context/sync.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/sync.py)（复用既有 [`HttpVLMProvider` `L122–192`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/sync.py#L122-L192) 与 [`L441–455`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/sync.py#L441-L455)）、[`src/wiki_context/config.py`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/config.py)（[`config_signature_dict` `L362–373`](file:///Users/wxk/Desktop/workspace/wiki-context/src/wiki_context/config.py#L362-L373)）
- **方案设计**：
  1. **拒绝重复造轮子**：`sync.py` 已内置零依赖 `HttpVLMProvider`（`WCTX_VLM_MODEL`）并将图注追加进 `doc.markdown` 喂入 FTS5。当前阶段**不新增 `WCTX_VLM_CMD`**（避免环境变量膨胀；未来若有离线无服务内网 CLI 刚需，再沿 `CommandOCRProvider` 统一扩展）；
  2. **三项精准补强**：
     - 在 `vault.json` 增加 `vlm_visual_pages` 精细开关并注册进 `config_signature_dict()`（保证配置变更自动反映于索引签名）；
     - **确立「仅允许镜像末尾追加（Tail-Append Only）」架构铁律**：任何离线 VLM/OCR 衍生文本只能追加在 `doc.markdown` 尾部（如 `## Extracted Visual Figures`），严禁前置或穿插正文平移行号；
     - 对 VLM 转写文本及外部 OCR 子进程 `stderr` 强制执行 `apply_secret_scrub`，并在拉起外部 OCR 子进程时剥离宿主机 `*_API_KEY` / `*_SECRET` / `*_TOKEN` 敏感环境变量。

---

## 四、架构红线、不变量与风险对策

所有优化合入必须无条件守住以下 6 条可验证工程底线，任一违背直接阻断合入：

1. **零默认第三方依赖**：`pip install wiki-context` 及全部子命令默认 100% 仅依赖 Python ≥3.11 标准库。
2. **引用行号绝对精确（`_walk_label` 不变量）**：任何 `[S#]` 块新增的 `doc_meta` 或 `bridge_hints` 只能位于正文之外的 `>` 元信息行，严禁向 `s["content"]` 注入任何非源文件行；[`tests/test_citation_line_range.py`](file:///Users/wxk/Desktop/workspace/wiki-context/tests/test_citation_line_range.py) 必须 100% 通过。
3. **ACL 绝对零泄密与零计数侧信道**：`doc_meta`、`also_at`、`failed_sources`、短文档扩容及向量粗筛/精排均须严格受当前用户 `ACLFilter` / `can_access_source` 约束；受限用户（`allow_all == False`）下 `index.tokens_df()` 调用次数必须为 `0`，Tier B 永不渲染具体文档计数 `N`。
4. **总字符预算单调受控**：无论开启 P0-1、P0-2（Top-12）或 P2-2，`_format_l2_blocks` 含全部块级 `>` 元信息行在内的总输出必须满足预算守恒（无 `per_floor × eff_k > l2_char_budget` 溢出）。
5. **毫秒级读链路 SLA 与滚动升级可用性**：90 服务器 11,249 篇生产库上，P0 全量合入后热态 `wiki_context` p50 保持 `≤ 55 ms`、侧车按页 `wiki_read` 保持 `≤ 10 ms`；`schema_version ∈ {1, 2}` 同进程双读确保旧索引重启零报错。
6. **内置防退化门禁**：`python3 -m unittest discover -s tests` 100% 通过，`run_benchmark.py` 保持 `4/4 + 1/1 Guardrail`，`run_hard_benchmark.py` 保持 **`HARD_COMPOSITE_SCORE ≥ 99.4`**（且 H10 补充非空 `also_at` 正向断言，消除空列表真空 PASS）。

---

## 五、分阶段实施路线图与量化验收门禁

### 阶段 0：前置地基重构（`v0.5.12` PR-0）
- **交付内容**：选块前预算核算与动态 `overhead_reserve`、`KBSnapshot.docs_by_source` 缓存、`_vocab_df_cache` 128k 扩容、独立引擎默认 `scrub_secrets`、`also_at` / `failed_sources` / `uncovered_facets` ACL 补齐。
- **验收门禁**：现有 `110+` 单元测试全绿，90 服务器热态 p50 不增反降，`HARD_COMPOSITE_SCORE == 99.4`。

### 阶段 1：`v0.5.12` 核心交付（P0-1 + P0-2 + P0-3，全零依赖）
- **前置探测**：在 90 服务器 11,249 篇生产库跑只读探测脚本，统计跳过外层 frontmatter 后文档头白名单命中率，锁定中文键名表。
- **必补单元测试**：
  - `doc_meta` 外层/内层双 frontmatter 解析、`shown_s <= meta_line_end` 免重复渲染、`v1` 旧索引双读静默降级、控制字符注入剥离及 `_walk_label` 回归单测；
  - `99 vs 199` 互斥数字不折叠、H10 子集/超集双向折叠（超集原位升格 + 正向断言 `also_at` 含副本路径）、`2600` 预算下 Top-12 总长不超限及含 deny 前缀时受限源 0 泄露单测；
  - 中文二元组分散命中不误判 Tier B（`GB/T 49999` / `量子弓网` / `体检报告` 保持 Tier A）、`P-02` 确证存在但窗裁未进槽归入 Tier B、`boundary_notes` 上限 6 不挤掉图片目录告警、以及受限用户 `tokens_df` 调用次数 `== 0` 单测。
- **同题集复测验收门槛**（`matched_ids_278.json` × `ds41max` / `kimi31hi`）：
  - `MultiHop-RAG comparison_query` & `temporal_query`：显著消除因缺来源/日期导致的拒答，目标冲击 **`≥ 70%`**，同时全局 `null_query ≥ 95%`（含受限 ACL 回归集）；
  - `RAMDocs all_gold_nw`：超越同模型 Direct 基线（实现相对 Direct **`≥ +2 pp` 净胜**，而非仅追平 `58%`），误信率压回 **`≤ 5%`**；
  - `FRAMES` 保持 `≥ 90%` 不退化。

### 阶段 2：`v0.6.0`（P1-1 两级语义混合侧路）
- **立项前原型门禁**：先用离线脚本在 NoLiMa-32K 与万篇库上实测验证两项硬指标——① **均值中心化 1-bit `recall@256` 相对精确 `float32` 重叠率 `≥ 0.95`**；② **清 OS 页缓存（冷态）下 Top-256 精排延迟**（决定精排层落盘 `float32` 还是顺序 `int8`）。
- **上线验收门槛**：默认关闭下延迟与内存增长 `0%`；开启混合模式后，`NoLiMa-32K` 首轮召回跃升至 **`≥ 70%`**，`HARD_COMPOSITE_SCORE` 与 4 处绝对分阈值分支在词法题上零回归，支持 `vault.json` ACL 规则热修改零停机。

### 阶段 3：`v0.6.x`（P2-1 L3 消歧冲突表 + P2-2 多跳桥接线索 + P3-1 PDF 视觉页摘要开关）
- **验收门槛**：`wctx lint` 在冲突演练库上准确报出 `warning` 且不误置 `ok=False`；FRAMES 首轮 `doc_all_hit`（`36.3%–42.5%`）提升并压减平均工具轮数；PDF 图表页经 `HttpVLMProvider` 尾追加后打通 FTS5 检索 → `wiki_inspect_visual` 闭环且 `_walk_label` 全绿。

---

## 六、评审决议记录（Finalized Architecture Decisions）

原草案第 6 节的 4 项待拍板问题已完成评审收敛并锁定如下：

| 决策项 | 最终拍板决议 | 取舍依据与备案记录 |
| :--- | :--- | :--- |
| **ADR-1：P0-1 文档头白名单、存储与渲染** | **封闭白名单 + `bm25.sqlite` `doc_meta` 表（`{1,2}` 双读）+ `shown_s > meta_line_end` 条件吸顶（`≤120` 字符，`budget ≤ 1500` 省略）** | 跳过外层转换器 YAML 后仅抽 `Source / Published / Effective / Author / Version / Standard` + 条件 `Title`；同事务 SQLite 存储消除崩溃撕裂与冷启动膨胀，删实时 `ml[:15]` 兜底确保单一真值源（记录 Architect 倾向 `docs.jsonl` 可选字段之少数意见）。 |
| **ADR-2：P0-2 短文档上限与折叠规则** | **弹性上限选 `12`（否定 `16`），前置 `provisional_l2_budget // 160` 门禁；先修对称无损子集折叠（含超集升格）与短文档 `dist_subj_toks` 旁路** | `16` 块在 `2600` 预算下必然触发 `per_floor` 溢出；对称子集 + 超集升格同时守住 RAMDocs 数字冲突不误折与 H10（`.md` 子集排在 `.docx` 超集前）零损折叠。 |
| **ADR-3：P0-3 `Tier B` 渠道与权限边界** | **保留 `missing_concepts` 仅装 Tier A，Tier B 柔和提示写入 `boundary_notes`（cap `4→6`，禁出计数 `N`）；受限态零 `tokens_df` 调用，中文靠 `P-02` ACL 短语探针确证 Tier B** | 既保护既有 API 契约与受限 ACL 零侧信道，又彻底规避中文重叠二元组跨文档散落引发的“假 Tier B”幻觉放行，且让多租户受限用户在本人可见文档内同样享有精准 Tier B 引导。 |
| **ADR-4：P1-1 向量形态与融合架构** | **升级为「均值中心化 1-bit 内存粗筛（~14.4 MB）+ 磁盘按需 Top-256 `float32` 精排」两级流水线；脱离 `gen-<id>` 无路径内容寻址 + 保 BM25 主量纲配 `semantic_slots=2`** | 跳出“全量 `float32`（460 MB / 3s）vs 全量 `int8`（仍 1.5s）”伪二选一，以 `~16 ms` 热态满足 `55 ms` SLA；无路径内容寻址彻底解耦代际清理与 ACL 热更新；`semantic_slots=2` 兼顾零重叠召回与 4 处 BM25 绝对分阈值门稳定。 |
