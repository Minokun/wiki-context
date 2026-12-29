# Active Backlog & User-Gated Items (Post-`v0.8.22`)

> 架构与记忆规范：[docs/memory-architecture.md](docs/memory-architecture.md) | 统一 MCP Hub：[docs/unified-mcp-hub-proposal.md](docs/unified-mcp-hub-proposal.md) | `v0.6.0` 方案：[docs/ima-and-v060-proposal.md](docs/ima-and-v060-proposal.md)

- [ ] **Remote gateway sync**：将远端共享网关节点同步升级至 `v0.8.22+` 版本并回归验证。
- [ ] **Microsoft Store MSIX submission**：完成 Windows MSIX 打包签名、商店元数据与提交审核。
- [ ] **PR-4b · `M7b` 30-session human blind eval**：使用 [examples/benchmark/run_memory_blind_eval.py](examples/benchmark/run_memory_blind_eval.py) 在 30 条真实会话上完成人工盲评（目标 `SNR >= 85%`、噪声 `< 10%`）。
- [ ] **M4 · P2-1 & P2-2**：单文档/专题一键交互式思维导图视图（Mermaid/Markmap）；会议录音转纪要（本地 Whisper / 云端 ASR）自动落库。

---

# Completed (`v0.8.22+`): Evolution-Aware Bi-Temporal Memory, Delta-Ops Portrait & Hardening

- [x] **Bi-temporal recall & bilingual NL span anchoring**：新增 `memory_temporal.py`（`occurred_start`/`occurred_end`、`as_of`/`time_from`/`time_to`、双阶段噪声掩码与 `(?<![本这上下])周报`/`周报(?!表)` 保护、仅内侧边界偏移安全裁剪、记忆化 `_temporal_status` + `min(now, span_end)` `floor=0.85` 衰减锚定、默认开启 `1.35x`/`0.85x` 与 `WCTX_MEMORY_FUSION_NOISE_GATE` 句法噪声门控）；移除 CLI `--temporal-boost` 与 MCP `temporal_boost` 暴露参数，保留环境变量兜底。
- [x] **Inline evolution trail & `proof_count`**：在 `MEMORY_SCHEMA_VERSION=1` 幂等加列支持 `proof_count`、`proof_refs`（`<=16`）、`evolution`（`<=2` 条，`<=160` 字符）；修复 `valid_until` 生命周期并支持 `session_id` 去重强化；`lint_memory` 增加 `inverted_occurred` 校验；`memory_dream` 保持源语言输出。
- [x] **Lock-protected delta-ops `PORTRAIT.md`**：基于块 ID 增量操作（`<!-- blk:b-... eids=... -->`、`summary_eids`、`.index/portrait_state.json` SHA-256 清单、确定性预剪枝、最新优先排序、不动点 HTML 注释剥离）与双文件 + 确认笔记磁盘 CAS 防并发复活；支持 `--force` / `--dry-run` / `--no-llm`。
- [x] **RSI 闭环与单次封存留出验证（`autoresearch/rsi-261229-1435`）**：`memory-defaults-v1` 单次配对留出验证 `51.8833`（`top1=0.40`）→ **`100.0`**（`top1=1.00`, `mrr=1.00`, `noise_clean=1.00`, `trap_fp=0`, `p95=2.37 ms`），`holdout-ledger.json` 保持 `SINGLE_SHOT_SEALED`（`opens_count=1`），`autoresearch/sim/memory_defaults.json` 已发布。
- [x] **Vault MCP、Console UI 对齐与隐私/凭据源加固**（`v0.8.22+` 集成收尾分支）：
  - `mcp_server.py`：`wiki_memory_recall` 支持 `as_of`/`time_from`/`time_to`，`wiki_remember` 支持 `occurred_start`/`occurred_end`/`session_id`，返回字段补齐 `proof_count`/`evolution`/`occurred_*`。
  - `console.py` & `MemoryPage.tsx`：`/api/memory/list` 时间筛选与字段对齐、`/api/memory/{create,update}` 事件时间编辑、新增 `GET/POST /api/memory/portrait` 与 `PORTRAIT.md` 可视化操作面板、`×{proof_count}` 徽章与可折叠演进轨迹。
  - LLM 凭据源 `(scheme, host, port)` 精确匹配校验、库级 `assert_vault_llm_allowed()` 外发闸门、`dream`/`portrait`/`harvester` 遵守 `incognito` 与 `private_projects`；跨平台 CI 修复（Ubuntu/macOS/Windows 与 Python 3.11/3.12/3.14）。

---

# Completed (`v0.8.0` – `v0.8.21`): Connectors, Auth, Unified Hub & Native Extractors

- [x] **`v0.8.21`**：Windows NSIS 升级门禁、文件锁释放校验与 MCP 自动恢复。
- [x] **`v0.8.20`**：零依赖原生脑图/流程图提取器（`.xmind`、`.mm`、`.opml`、`.mmap`、`.emmx`、`.vsdx`、`.drawio`）及 CAD（纯 Python `.dxf` + 外部转换 `.dwg`）。
- [x] **`v0.8.19`**：Web 控制台用户名/密码登录（`admin_auth.py`，PBKDF2-HMAC-SHA256、`0o600`、首登强改、重启持久 Cookie、CSRF 与 CLI 重置）；下线语音助手网关与局域网设备配对；双层 Wiki+L2 检索优化（自适应 Wiki 预算、ACL 安全 RM3 扩展、中文 `missing_concepts` 护栏）。
- [x] **`v0.8.18`**：钉钉群聊时间窗口与 `.doc` 下载、CSRF 自动刷新、远端主机分组控制与异步 WebView2 窗口。
- [x] **`v0.8.17`**：零依赖原生 Axure RP（`.rp`）原型文档提取器。
- [x] **`v0.8.15` – `v0.8.16`**：Windows 安装目录安全校验修正与 NSIS 预安装/卸载停服钩子。
- [x] **`v0.8.14`**：统一「添加知识库」选择器，集成 NAS、SVN 与飞书扫码只读连接器。
- [x] **`v0.8.12` – `v0.8.13`**：单组 Token 权限、自定义分组库 UI 与 ACL 互通；远端未授权库自动撤权清理及重授权自动恢复。
- [x] **`v0.8.10` – `v0.8.11`**：P0/P1 检索与无内容增量 FTS5、PDF 水印剥离与跨页表格拼接、远端软断开；RFC1918/ULA 内网私有 LLM 允许明文 HTTP 与免密访问。
- [x] **`v0.8.8` – `v0.8.9`**：全链路同步进度（扫描/校验/提取/索引）与耗时计时；外发文案升级为「云端模型访问」并默认允许已升级远端库。
- [x] **`v0.8.4` – `v0.8.7`**：钉钉连接器定时增量同步（`off/1h/1d/1w/1m`）、群聊与听记结构化归档、可选隐私隔离闸门、本地只读 `wiki-dingtalk` MCP 及真实 `dws-cli` 兼容修复。
- [x] **`v0.8.2` – `v0.8.3`**：统一只读 `wiki-kb` MCP Hub、解耦 `wiki-memory`、远端 `/v1` 联邦与 19 客户端自动迁移；Web/DGX 自动更新（GitHub 镜像容灾与进程内无缝重启）。
- [x] **`v0.8.0` – `v0.8.1`**：钉钉文档/表格/AI 表格/听记只读集成、跨库救援与引用置顶；问答库范围选择器折叠弹窗与知识库总览/单库检视器分离。

---

# Completed (`v0.7.0` – `v0.7.4`): Office Document Studio, Visual Assets & Hermes Client

- [x] **`v0.7.4`**：Hermes Agent 客户端自动发现、无损 YAML 同步与自动触发规则。
- [x] **`v0.7.3`**：定时更新提醒（24 小时延后/跳过防打扰）与问答侧栏可折叠。
- [x] **`v0.7.1` – `v0.7.2`**：多轮对话历史预算保活、零差异索引空跑修复、DOCX/PPTX 逐项内嵌原图展示（`wctx-asset`）与按需 ZIP 静态服务。
- [x] **`v0.7.0`**：Office 文档工作室 Agent、多模态 VLM 视觉质检、懒加载 Mermaid/图表/KaTeX/表格渲染器及沙箱化纯标准库 OOXML 模板与图表引擎。

---

# Completed (`v0.6.0` – `v0.6.1`): ima 只读同步源 + 搜读写闭环升级

> 详细方案与架构设计：[docs/ima-and-v060-proposal.md](docs/ima-and-v060-proposal.md)
> 说明：`v0.6.1` 中实验性引入的语音助手网关与局域网 6 位配对码已在 `v0.8.19` 正式移除。

- [x] **M1 · P0-1 问答「图文并茂」原图内嵌展示**：`assistant_tools.py` 透传并合并 `visual_assets` + `GET /api/assistant/visual-asset` 权限校验接口 + `VisualAssetStrip.tsx` & `AskHomePage.tsx` 回答内嵌缩略图与高清灯箱。
- [x] **M1 · P0-2 问答「边问边记」一键沉淀**：`POST /api/assistant/save-note` 支持一键将问答结论带出处存为指定本地库 Markdown 笔记（严格写入 `wiki_root`，自动触发 `rebuild_index`）或写入第 4 层记忆，前端新增「沉淀」按钮与弹窗。
- [x] **M2 · ima 外部只读数据源对接（客户端登录 + 递归同步）**：
  - [x] Tauri 客户端内嵌受控 Webview 打开 `https://ima.qq.com/agent-interface`，支持登录授权后自动回传/一键保存 `Client ID` 与 `API Key`（0600 权限存储，保留手动粘贴兜底）。
  - [x] `src/wiki_context/ima_sync.py`：实现 ima OpenAPI 个人库/共享库/笔记增量只读同步（显式处理 `get_knowledge_list` 多层子文件夹递归），自动接入现有 `sync_vault()` + FTS5 + 跨库问答 + MCP。
  - [x] 前端 `VaultsPage.tsx` 新增「连接腾讯 ima（只读同步）」入口与手动同步与断开控制。
- [x] **M3 · P1-1 网页 / 公众号 URL 一键入库**：`src/wiki_context/web_import.py` + `POST /api/vaults/import-url` + 正文/公众号抽取转 Markdown + URL 哈希去重 + `VaultsPage.tsx` 批量粘贴链接入库弹窗。
- [x] **M3 · P1-2 深度研究 / 复杂任务报告模式**：`deep_research_answer()` 三阶段编排（大纲与子问题拆解 → 多轮跨库深检 → 长报告综合）+ `src/wiki_context/report_export.py` + `POST /api/assistant/export-report`（Markdown / 纯标准库 Word `.docx`）+ 问答页「快速问答 / 深度报告」切换与一键导出按钮。
- [x] **`v0.6.1` 稳定性加固**：问答运行循环收敛、SQLite 连接泄漏修复、内存/助理预算与独立网关配置加固（Python 300/300+ 全量通过）。

---

# Completed (`v0.5.32`): 缺失源页面编译卡死修复与提示优化
- [x] **排除全来源缺失页面避免编译死循环**：[src/wiki_context/compiler.py](src/wiki_context/compiler.py) + [src/wiki_context/console.py](src/wiki_context/console.py) — 新增 `_resolve_stale_source_mirrors()` 统一校验待更新页面镜像存在性；将所有引用源均已删除的 `missing` 页面从 `stale_pages` 移入 `skipped_missing_pages`（不再计入待整理数），部分源删除时刷新并自动清理 frontmatter 死链来源。
- [x] **前端提示优化与构建**：[deploy/web/src/pages/VaultsPage.tsx](deploy/web/src/pages/VaultsPage.tsx) + [deploy/web/src/App.tsx](deploy/web/src/App.tsx) — 明确展示 `skipped_missing_pages` 提示，消除「新增 0 篇、更新 0 篇」误导提示；已重新构建 `ui_dist`。
- [x] **回归测试与发布**：[tests/test_compiler_and_lint.py](tests/test_compiler_and_lint.py) 新增全缺失跳过与部分缺失清理 2 项单元测试（全部通过）；已同步升级版本至 `0.5.32` 并推送 `main` + tag `v0.5.32`（`d08e520`）。

---

# Completed (`v0.5.27`): Zero-Drop Watcher Resync & Raw-Source Unsynced Detection
- [x] **Zero-drop watcher resync**: [deploy/desktop/src-tauri/src/watcher.rs](deploy/desktop/src-tauri/src/watcher.rs) + [src/wiki_context/watcher.py](src/wiki_context/watcher.py) + [src/wiki_context/console.py](src/wiki_context/console.py) — tagged source vs wiki watch events (`changed_scope`), raised debounce to `5s`, queued follow-up resyncs during active sync/compile/8s cooldown instead of dropping, ignored `wiki` compile-echo events, and cancelled pending timers on `close()`.
- [x] **Raw-source unsynced detection & UI**: [src/wiki_context/sync.py](src/wiki_context/sync.py) + [src/wiki_context/console.py](src/wiki_context/console.py) + [deploy/web/src/layouts/AppShell.tsx](deploy/web/src/layouts/AppShell.tsx) + [deploy/web/src/pages/VaultsPage.tsx](deploy/web/src/pages/VaultsPage.tsx) — persisted `source_size`/`source_mtime_ns` in `.manifest.json`, added `detect_unsynced_sources()` (`unsynced_count`/`unsynced_sample`) + 3s TTL cache in `list_vaults_detailed()`, and surfaced amber unsynced indicators & sync button highlights in the UI.
- [x] **Verification & Release `v0.5.27`**: Python **273/273** OK, Rust **2/2** OK, Web typecheck + **18/18** TS tests OK; built & installed desktop app, synced `wiki-personal`.

---

# Completed: Memory Broker Delivery「连接即订阅」(`post-v0.5.25`)

> Root cause of the 2026-12-07 "EVA S31 会话记忆完全未触发" test: DSH had no `wiki-memory` endpoint (client sync ran with `memory_mcp_enabled=false`), delivery was pull-only (agent never called any MCP tool in 59 tool calls), and vault `wiki_context` never consulted the global memory store. Design: [docs/memory-architecture.md §5](docs/memory-architecture.md) | Incident report & backlog: [docs/memory-delivery-incident-report-20261207.md](docs/memory-delivery-incident-report-20261207.md)
- [x] **Broker access layer**: [src/wiki_context/memory_broker.py](src/wiki_context/memory_broker.py) — connect-time Core/project digest (`WCTX_MCP_MEMORY_INJECT`, default 2400 chars), dominance-gated fusion (`top >= 12`, `>= 60%` of top, max 3), `trust_tier >= 2` + `private_projects` + incognito + other-agent `agent`-scope filters
- [x] **`wiki-memory` connect = subscribe**: [src/wiki_context/memory_mcp.py](src/wiki_context/memory_mcp.py) `initialize` instructions now carry the digest (project via `roots[0]` / `WCTX_PROJECT` / cwd) + broker wording; DSH `clientInfo` alias
- [x] **Vault servers fuse memory**: [src/wiki_context/mcp_server.py](src/wiki_context/mcp_server.py) + [src/wiki_context/context.py](src/wiki_context/context.py) — local stdio `wctx serve` attaches the broker when `memory_mcp_enabled=true` and the vault is console-registered (`WCTX_FEDERATE_MEMORY=1|0` override; gateway/test vaults never federate); `wiki_context` renders `## 附加B、 跨项目记忆` `[M#]` + `memory_covered_concepts` hint while keeping the vault gap honest; `wiki_memory_recall` → `global_memories` (`include_global`, `project`); `wctx context --project`
- [x] **DSH trigger client**: [src/wiki_context/agent_triggers.py](src/wiki_context/agent_triggers.py) manages `~/.dsh/AGENTS.md` routing rule; memory rule now mandates a session-start `memory_recall(project=<workspace>)` bootstrap
- [x] **Tests & regression**: [tests/test_memory_broker_delivery.py](tests/test_memory_broker_delivery.py) (6 tests OK) · full suite **256/256 OK** (67.6s) · `wctx memory serve --test` OK · `serve --test` OK · benchmark **4/4 + 1/1 Guardrail** (median 4.85 ms) · hard benchmark **8/8 | MRR 0.917 | Guardrail 100% | HARD_COMPOSITE_SCORE=99.4**
- [x] **Live verification (DSH)**: `wctx memory sync-clients --client dsh` → `wiki-memory` registered in both DSH profiles (hot reload spawned `wctx memory serve`, `memory_mcp_enabled=true`) + `~/.dsh/AGENTS.md` routing rule. Cold-start subagent in the EVA workspace: with the old optional wording the model made **0 memory calls in 69 tool calls** (repo grep only, same failure as the original session); with the mandatory first-step rule the **first tool call is `memory_recall(project=<workspace>)`** and the answer cites the accepted night-sky art + on-device rendering contract
- [x] **DSH hard injection (`P1-2`), DSH harvester (`P2-1`), MCP resource push (`P3-2`), & upgrade auto-reload (`P3-3`) for `v0.5.26`**:
  - [src/wiki_context/agent_triggers.py](src/wiki_context/agent_triggers.py) + [src/wiki_context/clients.py](src/wiki_context/clients.py) + [src/wiki_context/cli.py](src/wiki_context/cli.py): added `wctx hook dsh` and managed Cordis plugin `~/.wiki-context/dsh-plugin/wiki-context-memory.mjs` (`wctx-memory-bootstrap` in `cordis.patch.yml`) for once-per-session `<system-reminder>` memory hard injection.
  - [src/wiki_context/memory_harvester.py](src/wiki_context/memory_harvester.py) + [src/wiki_context/cli.py](src/wiki_context/cli.py) + [deploy/scripts/build_engine.py](deploy/scripts/build_engine.py): added incremental `.jsonl.zstd` DSH session harvester (`harvest_dsh_sessions`, `--dsh-dir`, hidden-import `compression.zstd`).
  - [src/wiki_context/memory_mcp.py](src/wiki_context/memory_mcp.py): added MCP `resources/list`, `resources/read`, `resources/subscribe`, `resources/unsubscribe`, and `notifications/resources/updated` push on writes & background disk changes.
  - [src/wiki_context/ops.py](src/wiki_context/ops.py) + [src/wiki_context/console.py](src/wiki_context/console.py) + [deploy/web/src/pages/NetworkPage.tsx](deploy/web/src/pages/NetworkPage.tsx): added `detect_stale_mcp_processes`, `auto_reload_after_upgrade()`, `POST /api/clients/reload-stale`, and UI stale-process banner.
- [x] **Pre-packaging fixes (`P3-1`, `P2-2`, connect digest fallback & budget)**:
  - [src/wiki_context/memory.py](src/wiki_context/memory.py): tightened `_classify_memory_relation` (`explicit_update_signal` & `similar_topic_overlap`) to require meaningful `jaccard`/`overlap` alignment and ignore project-self entity names, eliminating false-positive supersede/conflict flags on unrelated memories (+ regression tests in [tests/test_memory_update_and_conflicts.py](tests/test_memory_update_and_conflicts.py)).
  - [src/wiki_context/memory_mcp.py](src/wiki_context/memory_mcp.py) + [src/wiki_context/memory_broker.py](src/wiki_context/memory_broker.py): `connect_instructions()` now falls back through `roots[0]` → `WCTX_PROJECT` → git `cwd`, and `build_digest()` reserves budget for current-project memories so global rules cannot crowd them out (+ tests in [tests/test_memory_broker_delivery.py](tests/test_memory_broker_delivery.py)).
  - [src/wiki_context/console.py](src/wiki_context/console.py) + [src/wiki_context/memory_broker.py](src/wiki_context/memory_broker.py) + [src/wiki_context/agent_triggers.py](src/wiki_context/agent_triggers.py): defaulted `memory_mcp_enabled` to `True` unless explicitly disabled in `console.json` (+ tests in [tests/test_memory_kb_and_clients.py](tests/test_memory_kb_and_clients.py) & [tests/test_memory_broker_delivery.py](tests/test_memory_broker_delivery.py)).
- [x] **Release `v0.5.26`**: built engine, macOS app/DMG & wheel, updated `/Applications/wiki-context.app`, synced DSH (`wctx-memory-bootstrap` + `WCTX_MCP_VERSION` bump), and verified live.

---

# Completed Milestone (`v0.5.24`): 问答首页与跨库 Agent

> Draft & Final Spec: [docs/assistant-home-proposal-v0524.md](docs/assistant-home-proposal-v0524.md) | Eval Report: [docs/assistant-eval-report-v0524.md](docs/assistant-eval-report-v0524.md)
> 工期：第一期 **35.5 人天**（已完成 V/B1/B2/B3/B4/F1/F2/E 及远端共享网关安全同步升级）；第二期约 **7.5 人天**
- [x] 旧版网关远端库：视为未声明，使用者确认后可用（2026-12-05 用户决定）
- [x] 对草案完成 3 轮冷启动对抗评审并定稿（9/9 盲审全票，R3 均分 9.23/10，3/3 评委确认 0 阻断硬伤）
- [x] 用户确认定稿方案后启动步骤 V 与全量实施
- [x] **V (1.5d)**：流式/非流式工具调用与思考模式抓包、现网远端网关 `/v1/context` 与 `/v1/read` 实测、Node v26 原生 `node --test` 运行 `.test.ts` 验证
- [x] **B1 (6.0d)**：Agent 循环（[src/wiki_context/assistant.py](src/wiki_context/assistant.py) + [tests/test_assistant_agent.py](tests/test_assistant_agent.py) — 双路径 `tool_calls`、伪标签拦截、`delta.content` 缓冲、多工具补 `Skipped`、2 轮折叠与 2.2 万输入守卫、30s 强制作答、内存降级缓存、`CancelToken.cancel(reason)`）
- [x] **B2 (3.5d)**：工具执行器与 `EvidencePool`（[src/wiki_context/assistant_tools.py](src/wiki_context/assistant_tools.py) + [src/wiki_context/telemetry.py](src/wiki_context/telemetry.py) + [src/wiki_context/mcp_server.py](src/wiki_context/mcp_server.py) + [tests/test_assistant_tools.py](tests/test_assistant_tools.py) — 双工具硬白名单、双向跨敏感池隔离、0-based `page_num`、安全区间合并、3000 字截断、勘误补全、反向剥离 Markdown 兜底、双端遥测与 `_write_audit` 脱敏）
- [x] **B3 (4.5d)**：网关与权限（[src/wiki_context/gateway.py](src/wiki_context/gateway.py) + [src/wiki_context/discovery.py](src/wiki_context/discovery.py) + [src/wiki_context/console.py](src/wiki_context/console.py) + [deploy/web/src/pages/AccessPage.tsx](deploy/web/src/pages/AccessPage.tsx) + [deploy/web/src/pages/NetworkPage.tsx](deploy/web/src/pages/NetworkPage.tsx) + [tests/test_gateway_llm_egress.py](tests/test_gateway_llm_egress.py) — 外发开关元数据与同摘要首匹配确定性、`sensitive` 铁律、`/v1/whoami` 与 `/v1/vaults` 新字段、`omit_query` 与 `only_local` 遥测脱敏、控制台与配对码接口及 UI 构建）
- [x] **远端共享网关安全同步升级**：安全合入 B2/B3（外发策略、敏感库 `only_local` 铁律、`/v1/whoami`、`/v1/vaults` `domain_profile`、`omit_query` 双端审计与遥测脱敏、UI 控制面板）并完整保留既有加固；远端测试全过并完成服务重启实测
- [x] **B4 (5.0d)**：控制台服务化（[src/wiki_context/conversation_store.py](src/wiki_context/conversation_store.py) + [src/wiki_context/assistant.py](src/wiki_context/assistant.py) + [src/wiki_context/console.py](src/wiki_context/console.py) + [src/wiki_context/mcp_server.py](src/wiki_context/mcp_server.py) + [tests/test_assistant_console_service.py](tests/test_assistant_console_service.py) — 统一 `/api/assistant/*` 前置守卫、全量 `console.json` 并发锁收敛与改名联动、4s 独立可取消预检、3s/12s 可取消远端调用、`ConversationStore` 防复活 tombstone/0600/模型与池锁定、跨库 Agent SSE、`citation-read` 与双端脱敏及 `start`/`end` 行号传递一致修复）
- [x] **F1 (8.5d)**：问答首页（[deploy/web/src/pages/AskHomePage.tsx](deploy/web/src/pages/AskHomePage.tsx) + [deploy/web/src/hooks/useAgentChat.ts](deploy/web/src/hooks/useAgentChat.ts) + [deploy/web/src/components/SafeMarkdownView.tsx](deploy/web/src/components/SafeMarkdownView.tsx) + [deploy/web/src/components/RemoteConfirmModal.tsx](deploy/web/src/components/RemoteConfirmModal.tsx) + [deploy/web/src/utils/assistantMarkdown.ts](deploy/web/src/utils/assistantMarkdown.ts) + [deploy/web/src/utils/assistantPoolRules.ts](deploy/web/src/utils/assistantPoolRules.ts) + [deploy/web/src/layouts/AppShell.tsx](deploy/web/src/layouts/AppShell.tsx) + [deploy/web/src/App.tsx](deploy/web/src/App.tsx) — 三栏问答首页与 Tab 隐藏保活、跨敏感池互斥与无痕提示、零第三方依赖 Markdown 渲染与越界引用抑制、原生 `<dialog>` 未声明确认与描述编辑、按库出处分组与重读原文）
- [x] **F2 (1.5d)**：导航智能默认页切换（`shouldDefaultToAskTab` + 用户切页锁防覆盖）、[deploy/web/src/pages/VaultsPage.tsx](deploy/web/src/pages/VaultsPage.tsx) 远端安全状态标签与「问答路由备注（≤120字）」保存、[deploy/web/src/pages/WorkbenchPage.tsx](deploy/web/src/pages/WorkbenchPage.tsx) `nonce` `jumpPayload` 屏蔽 `autoSeededVaultRef` 并发覆盖与右侧高亮 `citationPreview`（严格 0-based `pageNum` 展示 `+1`）；Node v26 TS 单测 **10/10 OK**、类型检查与生产构建通过
- [x] **E (5.0d)**：40 题脱敏评测集与脚本（[examples/benchmark/assistant_eval_40q.json](examples/benchmark/assistant_eval_40q.json) + [examples/benchmark/eval_assistant_v0524.py](examples/benchmark/eval_assistant_v0524.py) — `--dry-run` 全过）、3 轮标准 API 接口实测（191/192 成功，G11 首调 **85.71%** + 拒答 **100%**、G12 已引句精 **98.46%** / 块级 **98.90%**、G13 多跳 **83.33% vs 33.33%**（+50pp）、G14 中位输入 **10,721 token** / P90 **25.07s**，详见 [docs/assistant-eval-report-v0524.md](docs/assistant-eval-report-v0524.md)）、版本号同步 `0.5.24`、实时浏览器 E2E 验收全过、桌面端集成打包与全量回归通过

---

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
