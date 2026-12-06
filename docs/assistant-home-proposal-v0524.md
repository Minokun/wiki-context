# 问答首页与跨库 Agent 方案

> **状态**：**第一期已完成实施与评测收口（v0.5.24）** — 全量前后端单测、40 题三轮 DeepSeek 实测（G11–G14 全过）及实时浏览器 E2E 联调已落地
> **发布版本**：v0.5.24（基于 v0.5.23 检索页单库问答演进）
> **评测报告**：[assistant-eval-report-v0524.md](./assistant-eval-report-v0524.md) | **评测套件**：[assistant_eval_40q.json](../examples/benchmark/assistant_eval_40q.json)
> **工作量**：第一期 **35.5 人天**（含开工前验证 V 1.5 天，若 V 推翻协议假设 B1 另加 1–2 天）；第二期约 **7.5 人天**
> **定稿来源**：[autoresearch/reason-261206-1052/final-plan.md](../autoresearch/reason-261206-1052/final-plan.md) | [评审摘要](../autoresearch/reason-261206-1052/summary.md)

## 1. 目标与边界

**第一期做：**新建干净的「问答」首页；模型自主调用只读工具检索全部已授权库（含远端挂载库）并多轮追查；网关令牌新增「提供方开关」并强制敏感库底线；旧版网关未声明经显式确认可用；本机保存非敏感对话历史，重开后按当前权限重读出处。

**第二期：**独立关键词搜索工具（需网关新增 `/v1/search`）、Anthropic 协议工具调用（一期走降级）、问答专用模型（解耦授权绑定）、同轮工具并行、`@库名` 快捷指定、历史检索与改名。

**不做：**管理操作、对接钉钉/飞书/企业微信、全网搜索、笔记创作、历史云同步。

**不变：**核心引擎与 MCP 原语保持零大模型、零第三方 Python 依赖（`dependencies = []`），不改既有检索排序行为；现有「问答与检索」页保留为调试工具，其单库问答链路不变。

**一期只留两工具的依据：**`wiki_context` 与 `/v1/context` 已透传 `focus_terms`，`wiki_read` 与 `/v1/read` 已支持 `mode=outline` 看提纲与按行/页深读。收敛为 `kb_context` 与 `kb_read` 即可完成换库、换问法、换关键词、看提纲与精读闭环，仅缺「精确词全库枚举」。因远端尚无 `/v1/search` 且 `/mcp` 禁用了 `wiki_search`，主力远端库（约 1.14 万篇）不可覆盖；一期克制为两工具，避免弱模型多一个跨端行为不一致的选项。

---

## 2. 界面与前端状态机

- **导航与默认页：**导航首位新增「问答」；模型就绪且存在 ≥1 个已授权库时设为默认页，否则仍可进入并展示引导卡片；原「知识库」页退居次位（`App.tsx`）。
- **库范围与跨敏感池互斥：**输入框上方展示可检索库，默认全选已授权库，可点选增减，并实施严格跨池互斥：
  - 勾选任一**本地 `sensitive=True` 库**时，自动将**全部远端库**置灰互斥；
  - 勾选任一**远端 `only_local` 或远端 `sensitive=True` 库**时，自动将**其他全部远端库**及**本地 `sensitive=True` 库**置灰互斥（仅可单选该远端库或搭配本地非敏感库）；
  - 置灰时内联提示「含敏感/仅本机库时不可跨池混问」，阻断敏感实体随检索参数跨池外泄。
- **已有对话池锁定（无痕防撕裂）：**普通对话落盘后，Turn 2+ 禁止在同一会话内追加勾选本地 `sensitive` 或远端 `only_local`/敏感库（前端置灰并引导「新建无痕对话」，后端对已落盘 `conv_id` 混入敏感库返回 403）。凡含敏感/`only_local` 库的对话全程标明「无痕会话（不保存历史）」。
- **流式展示与过程折叠：**回答流式输出；过程行（「检索〈库〉：关键词」「阅读〈文件〉行号/提纲」）默认可折叠。零调用作答按语境区分标签：
  - **无历史首轮零调用：**标注「未检索知识库」，不渲染任何 `[n]` 引用；
  - **有上轮成功回答的追问零调用：**标注「基于本对话上文作答（未新增检索）」，不新增引用编号；
  - **模型不支持工具降级：**标注「当前模型不支持自主检索」。
- **出处与跨页精确跳转：**正文 `[n]` 可点，越界编号不成链接；右侧出处面板按库分组显示来源、行号/页码（前端展示统一 `page_num + 1`）、片段与勘误，带「在检索测试中打开」。点击后 `App.tsx` 向 `WorkbenchPage` 传递带唯一 `nonce` 的 `jumpPayload = { nonce, vaultId, query, source, lineStart, lineEnd, pageNum }`：
  - `WorkbenchPage` 消费 `jumpPayload` 时立即将 `autoSeededVaultRef.current` 设为 `jumpPayload.vaultId`，**屏蔽默认自动用 `sampleQueries[0]` 并发重搜的 `useEffect` 竞态覆盖**；
  - 同步调用 `POST /api/assistant/citation-read` 填入右侧独立 `citationPreview` 态展示原文与行段/页码高亮，不强依赖 Top-K `unifiedHits`（确保多轮 `kb_read` 深读来源也能精确预览）。
- **Markdown 渲染：**扩展现有纯前端渲染器（代码/加粗/引用），补全有序/无序列表与标题，抽为无第三方依赖的纯函数模块并加单测。
- **历史栏与会话保活：**左侧边栏支持新建、打开、删除（`POST /api/assistant/history/delete`）；主区支持停止、复制、连续追问。将流式会话状态提升至 `App.tsx` 层（或首页容器 CSS `hidden` 保活挂载），切换 Tab 不中断在途任务；全客户端沿用单槽互斥，被新请求顶替时明确提示「已被新的问答请求中断」。
- **配套页面入口：**「共享权限」页（`AccessPage`）新建/编辑令牌及配对弹窗增加三档外发开关与状态徽章；「知识库」页（`VaultsPage`）远端详情卡与未声明确认弹窗均支持编辑「补充描述（≤120 字）」。

---

## 3. 后端与网关设计

### 3.1 Agent 循环（`assistant.py` 新增函数，现有 `answer` 保留）

- **统一双工具（本地与远端一致）：**
  - `kb_context(vault, question, focus_terms?)`
  - `kb_read(vault, source, start?, end?, page_num?, mode?)`（`mode` 为 `lines` | `outline`，`page_num` 严格 0-based）
- **库目录注入与清洗：**系统提示注入本次授权且生效的库目录（`id`、名称、文档数、领域描述、关键词）。远端库优先取新网关 `/v1/vaults` 回传的 `domain_profile`，旧网关或缺失时取用户手填 `manual_description`。入 Prompt 前统一截断清洗（`domain<=80`、`entity_hints<=6` 项且每项 `<=30`、`query_tips<=80`、`manual_description<=120`），剥离控制符与 `<`/`>` 尖括号，并经 `apply_secret_scrub` 脱敏。
- **共享引用编号格式：**`kb_context`/`kb_read` 返回给模型的 `tool_result` 与强制作答/降级复用 `build_messages` 共用统一条目格式 `_format_evidence_entry`：`[{n}] ({vault_name}) {source} | {heading} | {Lstart-Lend 或 Page P+1}`（含勘误时紧随 `> 📌 [人工勘误]: ...`），保证自主作答与强制作答引用支持率一致（G12）。
- **顺序执行、旧轮折叠与预算控制（对齐 G14）：**
  - 工具顺序执行；若单轮模型返回 `N > 1` 个 `tool_calls`，按序逐个执行，中途触及次数或 token 预算上限时，对剩余 `tool_call_id` **必须**补回 `{"role": "tool", "tool_call_id": ..., "content": "Skipped: budget limit reached."}`，确保消息序列满足 OpenAI 协议配对校验；
  - 单次 `kb_context` 限 `max_tokens=1000`；单次 `kb_read(mode="lines")` 硬限 `max_chars=3000`；累计证据上限 `1.2 万` token；最多 `5` 轮、`8` 次调用；总时限 `180` 秒；
  - **防上下文重传爆炸：**构造下轮 `messages` 时，仅保留最近 **2 轮** 工具调用的完整 `tool_result` 正文，更早轮次折叠为紧凑索引（`[n] {vault_id}:{source} L{start}-L{end}（已入证据池，需重看请调 kb_read）`）；同时维护累计输入 token 预估守卫，达到 **`2.2 万` tokens**、剩余时间不足 `30` 秒或触及任一上限时，立即终止后续工具轮并进入强制作答（保留已采证据，使 5 轮累计输入稳定在 2 万 tokens 内，满足 G14 ≤ 3 万门禁）。
- **OpenAI 兼容协议与双路径鲁棒性：**
  - `disable_thinking=True` 且启用工具时，初始 `max_tokens` 放宽为 `max(2048, min(cfg_tok, 4096))`（防硬锁截断长参数）；
  - 扩展 `_call_openai_compat` 使**流式（按 `index` 聚合 `delta.tool_calls`）与非流式回退（解析 `message.tool_calls`）均支持提取工具调用**；只要存在非空 `tool_calls`、全部 `arguments` 通过 `json.loads` 且 `finish_reason != "length"`，即视作工具轮执行（兼容末包 `finish_reason="stop"` 或附带 `usage` 空包）；
  - **流式中间 `delta.content` 缓冲防脏拼：**携带 `tools` 的工具轮中先在服务端缓冲 `delta.content` 直至流结束：存在合法 `tool_calls` 时将伴随文本并入过程提示后执行工具；若 `finish_reason=="length"` 致参数残缺，丢弃残缺调用与缓冲碎片直接进入无 `tools` 流式强制作答；若 `tool_calls` 为空且首轮含伪调用文本，转入降级；否则推送正常回答文本；
  - **跨轮思考字段规则：**同用户轮 tool-calling 循环将助手消息连同 `tool_calls` 与 `reasoning_content` 原样回传；**跨用户轮（Turn 1 → Turn 2）**剥离 `reasoning_content`（防 400），仅保留精简上轮正文摘要（≤600 字）与紧凑「上轮已引用来源列表（`source` + `heading` + 行号）」；
  - 仅在无工具调用的纯正文输出阶段保留「空正文时思考耗尽提额重发或报错」逻辑。
- **降级判定、伪标签拦截与内存缓存：**
  - 首个带 `tools` 请求经现有 400/422 回退仍被拒（或返回明确提示不支持 tools 的 500/501），或**首轮 `tool_calls` 为空但输出包含 `<tool_call>` / `<|tool_call|>` / `kb_context(` / `kb_read(` / `{"name": "kb_` 等伪调用文本**时，拦截输出并触发降级；
  - 降级结果按 `(base_url, model)` **仅写入当前进程内存缓存**（配置变更或重启重置，界面支持手动清除重测；**严禁写入 `console.json`**）；后续轮遇 400 转强制作答；不因「模型当轮正常答出而未调工具」误判不支持。`/api/llm/test` 增加工具探测（`max_tokens >= 1024`）时仅返回结果给前端，不改写运行态缓存或持久配置。Anthropic 协议一期直接走降级。
- **共享强制作答与降级：**均复用无 `tools`、无 `tool_choice` 的「编号证据 + 问题 → 流式生成」步骤（`build_messages`）。降级路径为「所选库（带 `cancel_token`）各检索一次 → 汇总生成」。

### 3.2 统一证据池 `EvidencePool` 与 `kb_read` 契约

在宿主层实现跨库多轮 `EvidencePool`（不再直接套用单库 `build_evidence_bundle`）：
- **统一结构与零基页码：**`Citation = {n, vault_id, vault_name, layer, source, line_start, line_end, page_num, note_id, heading, snippet, errata_pins}`，跨库跨轮全局递增分配 `[n]`。全链路（`EvidencePool`、`Citation`、`kb_read`、`citation-read`、`jumpPayload`）严格约定 `page_num` 为 **0-based**（强制使用 `page_num is not None` 判空，严禁 truthy 判空丢弃第 0 页）。
- **确定性去重与安全区间合并：**
  - `memory` 按 `(vault_id, note_id)` 去重；`page_num` 按 `(vault_id, source, page_num)` 去重；
  - 行段按 `(vault_id, source)` 检查区间重叠（相交或间隔 ≤3 行）：复用原编号 `[n]` 并扩展 `line_start = min`、`line_end = max`；**绝不强行拼接带省略号或表头的窗口文本**，仅当新 `kb_read` 范围完全覆盖旧区间（`new_start <= old_start and new_end >= old_end`）时用新原文替换 `Citation.snippet`；`tool_result` 始终返回本次新片段并标注 `Merged citation [n] (now L{min}-L{max})`。
- **`outline` 隔离与勘误补全：**`kb_read(mode="outline")` 绝不进入 `EvidencePool`；`kb_read(mode="lines")` 返回后，本地按 `source` 查该库 `memory_store` 补入 `errata_pins`，远端由 `EvidencePool` 检索同 `(vault_id, source)` 已有 `errata_pins` 补全随条目入上下文。
- **硬截断：**`kb_read(mode="lines")` 单次硬限 `max_chars=3000`（按完整行边界截断并附 `truncated: true, next_start`）；`mode="outline"` 硬限 `max_sections=60` 且 `max_chars=3000`。
- **旧网关 Markdown 兜底解析：**当远端 `/v1/context` 仅回传 `context_markdown` 时：
  - 对 `### [S\d+]` / `### [W\d+]` 标题行采用**行尾反向剥离**：先剥离尾部 `| 继续深读: ...` / `| Read more: ...`（解析 `start`/`end`/`page_num`），再剥离 `[Wiki关联溯源]` / `[via Wiki provenance]` 与 `[引用关联:...]` / `[via edge:...]`，再从右侧提取 `L(\d+)-L(\d+)` 或 `Page (\d+)`（遇到 `Page P` 时显式执行 `int(P) - 1` 转为 0-based），最后分离 `source` 与 `heading`，避免标题含 `|` 或 `()` 错位；
  - 补充 `memory_blocks` 行解析：匹配 `- **[note_id | kind by author]...:** text` 提取 `note_id`、`kind`、`author` 及正文入池（`layer="memory"`），按 `(vault_id, note_id)` 去重。

### 3.3 远端库访问、原子取消与预检

- **硬白名单与协议隔离：**工具执行器硬白名单仅放行 `kb_context` 与 `kb_read`；远端只调 `/v1/context` 与 `/v1/read`，**严禁调用 `/mcp`**（其检索只回 Markdown 无法编号且暴露写记忆工具）。
- **原子 `CancelToken.cancel(reason)` 与旧流自发顶替事件：**
  - 为 `CancelToken.cancel(reason: Literal["user", "replaced", "timeout"] = "user")` 增加首次写入有效的原子 `cancel_reason` 字段（受 `self._lock` 保护）；
  - `AssistantSessionManager.begin()` 在锁内对 `prev` 调用 `prev.cancel(reason="replaced")` 并返回新 `token`，**绝不跨线程写旧请求的 `wfile`**。旧流生成器与 SSE 线程读取 `token.cancel_reason == "replaced"` 后，在自身线程安全写入 `event: error`（`{"code": "replaced", "error": "已被新的问答请求中断"}`）并正常收尾退出。
- **独立可取消 `/v1/vaults` 预检与 15 秒远端超时：**
  - 提问入口第一步立即执行 `AssistantSessionManager.begin()`；随后按 `(gateway_url, token)` 去重，线程池并发调用**新建轻量预检 `_fetch_remote_vaults_cancellable`**——仅请求 `GET /v1/vaults`，强制走 `_build_cancellable_opener(cancel_token)`，总超时 4 秒，**不复用 `probe_remote_gateway`**（串行 3 请求无 `CancelToken`），也不读 `list_vaults_detailed` 的 15 秒 `_remote_probe_cache`，确保开关变更实时生效且毫秒级取消；
  - 所有远端 `/v1/context`、`/v1/read` 及 `citation-read` 均走 `_build_cancellable_opener(cancel_token)`，设为**连接 3 秒 / 读取 12 秒（总 15 秒，与现有 `query_registered_vault` 对齐）**，保障 1.14 万篇远端库冷查不误超时且停止/顶替时秒断 socket；单库超时或失败仅作工具错误返回模型，不中断其他库。

### 3.4 接口、`console.json` 并发锁、`ConversationStore` 与遥测脱敏

- **统一路由与前置守卫：**新增 `POST /api/assistant/agent-ask`（SSE，事件 `tool` → `evidence` → `thinking` / `delta` → `done` / `error`，显式 `Connection: close`）、`GET /api/assistant/history/list`、`GET /api/assistant/history/get`、`POST /api/assistant/history/delete`（复用统一 POST 守卫，不改 `do_DELETE`）、远端确认与描述编辑接口，以及 `POST /api/assistant/citation-read`（按当前授权与开关重读本地/远端原文，无权或失效时返回明确内联状态）。**全部 `/api/assistant/*` 既有与新增路由统一走同一前置守卫**：校验未禁用（404）且控制台仅绑定回环地址（403），POST 请求校验 Admin Token 与 CSRF/Origin。
- **`console.json` 全量并发锁收敛：**在 `ConsoleState` 封装 `_mutate_state(fn, *, touch_remotes=False, touch_tokens=False)`，按固定顺序先取 `self._lock` 再取 `file_lock(self.state_lock_file, blocking=True)`，在锁内重载最新文件并执行纯内存 `fn` 后原子写入（**严禁在 `fn` 内做网络请求或 `KBService` 重载**）。将 `console.py` 现有全部 7 处直写 `_atomic_write_json(self.console_file, ...)` 及其与 `remotes.json` / `tokens.json` 联动处统一收敛进 `_mutate_state`；`rename_vault_id` 同步迁移 `assistant.enabled_vaults`、远端确认绑定与历史关联 ID。`manual_description` 挂在远端库配置下，不随确认失效丢失。
- **防复活 `ConversationStore`：**每对话一 JSON 文件、原子写、`0600` 权限、保留最近 200 个；仅存问答文本、工具轨迹摘要、模型签名 `(base_url, model)`、隐私标记与出处定位（不存证据全文）。提问开始写入用户轮，每轮完成/中止/出错更新状态；删除时 `ConversationStore` 立即删文件、记录 `conv_id` 至内存 tombstone 集合并取消绑定该 `conv_id` 的在途任务，所有落盘写入前均在 `ConversationStore._lock` 内校验未入 tombstone，杜绝后台保活流写回已删会话。切换模型后原对话只读不可续问。**凡含本地 `sensitive` 库或远端 `only_local`/敏感库参与的对话禁止任何形式落盘**。
- **全链路遥测与审计脱敏闭环：**
  - 沿用现有固定列结构（每次提问一行、每次工具调用一行）。若本次会话含敏感/`only_local` 库，本机提问行与本次全部工具调用行强制 `omit_query = True`；同时在 `console.py` 与 `TelemetryStore._build_row` 双处强制校验：凡 `omit_query=True`，同步置空 `query`、`focus_terms`、`expanded_terms`、`hit_sources` 与 `missing_concepts`（仅留计数，不留敏感路径与词）；
  - 客户端向远端 `only_local`/敏感库发送 `/v1/context` 与 `/v1/read` 时附加可选字段 `"omit_query": true`（老网关自动忽略）；网关侧在 `cfg.sensitive` 为真、令牌策略为 `only_local` 或请求带 `omit_query=true` 时，同步置空远端 `telemetry.sqlite` 的查询/词/命中路径字段，并修复 `mcp_server._write_audit`（尊重 `cfg.sensitive` 与 `omit_query`，不再明文写 `query` 与 `missing_concepts`）。

---

## 4. 安全与权限

- **按库授权扩至远端：**沿用本地库默认关闭机制并扩到远端库（解除 `console.py` 排除）；授权绑定 `(base_url, model)`，变更需重确认。
- **网关 `TokenRegistry` 与 `sensitive` 底线铁律：**
  - 在 `TokenRegistry` 增设独立的令牌元数据映射（按 `tok_sha` 存储 `llm_egress_policy`：`allow` / `only_local` / `forbid`），**不改动 `Principal` 构造签名**；环境变量令牌（`WCTX_TOKENS`/`GW_KB_TOKENS`）固定视为 `undeclared`；修复 `authenticate_with_reason` 匹配循环，命中即确定性返回；
  - `/v1/vaults` 为每个可见库返回**单一权威生效值 `llm_egress`**（`allow` / `only_local` / `forbid` / `undeclared`）及审计字段 `sensitive`（bool）。**计算铁律：**若库 `cfg.sensitive == True`，即使令牌为存量未声明令牌或环境变量令牌，**绝不可回传 `undeclared`**，必须按 `(only_local, 令牌策略)` 取更严者（至少 `only_local`）；仅非敏感库配未声明令牌才回传 `undeclared`。旧版网关不回传 `llm_egress` 时客户端视为 `undeclared`。
  - `only_local` 与本地 `sensitive=True` 库仅允许 `127.0.0.1`/`localhost` 等回环模型；`forbid` 不可开启、不入目录、0 内容请求。开关是客户端约定而非加密屏障（持令牌者本可读取内容），用于约束内置问答并明示提供方意愿。
- **未声明确认绑定：**`undeclared` 经用户显式确认后可用，确认绑定 `(gateway_url, remote_vault_id, base_url, model)`；一旦提供方后续声明为 `only_local` 或 `forbid`，旧确认自动失效。
- **敏感会话隔离与防御纵深：**入循环前判定「会话含敏感库」（任选本地 `sensitive=True` 或远端 `only_local`/`sensitive=True`）及跨池合法性（本地 `sensitive` 不与任何远端混问；远端 `only_local`/敏感不与其他远端及本地 `sensitive` 混问，违者 403）；每次提问并发重查 `/v1/vaults`（失败则本次排除该库并提示）；本机库以管理员身份检索；发往模型前全量过 `apply_secret_scrub`；文档与远端画像均视为不可信数据，工具只读、范围受控、输出仅归当前用户。

---

## 5. 分阶段实施与工作量

**第一期合计 35.5 人天：**

| 步骤 | 内容 | 人天 |
|---|---|---:|
| V | 开工前协议抓包（DeepSeek/Ollama 分片与思考模式）、现网公司库实测、Node v26 TS 单测运行器验证与夹具固化 | 1.5 |
| B1 | Agent 循环：流式/非流式双路径 `tool_calls`、伪调用拦截降级、`delta.content` 缓冲、多工具顺序闭环补 `"Skipped"`、旧轮折叠与 2.2 万输入守卫、30s 强制作答、内存降级缓存、`CancelToken.cancel(reason)`；假模型单测 | 6.0 |
| B2 | 工具执行器与 `EvidencePool`：双工具与硬白名单、0-based `page_num`、安全区间合并、3000 字截断、勘误补全、行尾反向剥离与 `memory_blocks` Markdown 兜底、统一 `[n]` 格式、双端遥测与 `_write_audit` 脱敏 | 3.5 |
| B3 | 网关与权限：`TokenRegistry` 元数据表与确定性匹配、`sensitive` 铁律计算 `/v1/vaults`、`omit_query` 传透、`console.py` 令牌/配对接口、`AccessPage` 开关表单与单测 | 4.5 |
| B4 | 控制台服务化：全局 `/api/assistant/*` 守卫、`_mutate_state` 全量 7 处直写与 `rename_vault_id` 锁改造、独立可取消 `/v1/vaults` 预检、15s 远端可取消调用、`ConversationStore` 防复活 tombstone 与池锁定、`POST /api/assistant/history/delete`、`citation-read` | 5.0 |
| F1 | 问答首页：三栏界面（历史/对话与折叠过程/按库出处）、跨敏感池互斥与无痕切换提示、未声明确认流与描述编辑、Tab 保活、Markdown 扩展与 TS 单测 | 8.5 |
| F2 | 导航与默认页切换、`VaultsPage` 远端描述编辑、`WorkbenchPage` `nonce` `jumpPayload` 屏蔽自动播种与 `citationPreview` 高亮 | 1.5 |
| E | 40 题评测集与多轮评测脚本、DeepSeek 与本地模型各三轮评测及人工引用核验（G12）、全量回归、文档、Tauri 桌面与浏览器双端实测 | 5.0 |

*若步骤 V 推翻协议假设，B1 另加 1–2 人天缓冲。*

**第二期粗估约 7.5 人天：**网关 `/v1/search` 与搜索工具 2.0；Anthropic 工具调用 2.0；问答专用模型与授权解耦 1.5；同轮并行 0.5；`@库名` 与历史检索改名 1.5。

---

## 6. 验收门禁

**自动化测试（假模型与假网关，完全离线）：**
- **G1 回归：**现有 41 个 `unittest` 用例全过；引擎索引与检索原语无行为改动。
- **G2 授权、跨池隔离与脱敏：**未授权库不进目录且调用被拒（0 检索）；`forbid` 0 次远端请求；`sensitive=True` 配存量/环境变量令牌必生效为 `only_local`（配非回环模型 0 请求且禁确认绕过）；非敏感 `undeclared` 确认前 0 次、确认后可用且提供方声明后即失效；**本地 `sensitive` 混任何远端库、或远端 `only_local`/敏感库混任何其他远端库均返回 403**；敏感/`only_local` 会话本机与远端 `telemetry.sqlite` 同步置空 `query`/`focus_terms`/`expanded_terms`/`hit_sources`/`missing_concepts`，且网关 `_write_audit` 在 `cfg.sensitive`/`omit_query` 下不写明文；非回环绑定全 `/api/assistant/*` 返回 403。
- **G3 白名单：**调用 `wiki_remember` 等非白名单工具被拒，全链路 0 次 `/mcp` 请求。
- **G4 预算与强制作答：**无限调用假模型第 5 轮或第 8 次后强制作答；单轮多 `tool_calls` 超额后正确补 `"Skipped"` 不报 400；证据超 1.2 万、累计输入预估超 2.2 万或剩 30 秒强制作答且答案含已取编号；旧轮 `tool_result` 正确折叠；单次 `kb_read` 稳定截断在 3000 字符内。
- **G5 协议稳健性：**流式分片与非流式 `tool_calls` 均正确提取；同轮回传含 `reasoning_content`、跨用户轮剥离；`finish_reason="stop"` 附完整 `tool_calls` 正常执行；`finish_reason="length"` 残缺参数与当轮缓冲文本一并丢弃，强制作答无残片拼接；`<tool_call>` 等伪文本首轮拦截转降级；`focus_terms` 原样到达引擎与假网关。
- **G6 降级与标签：**首请求 `tools` 报 400/422/显式不支持 500 或输出伪工具标签时触发降级且仅存内存（不改 `console.json`），`/api/llm/test` 不改写运行态；首轮零调用标「未检索知识库」且无链接，追问零调用标「基于本对话上文作答」。
- **G7 取消、顶替与跳转保活：**独立 `/v1/vaults` 预检、工具执行中（假网关挂起 15s）与生成中取消或被顶替，3 秒内关闭全部上游与远端 socket；`CancelToken.cancel(reason="replaced")` 由旧流自身线程安全发出顶替事件；切走 Tab 再切回在途任务不中断；`WorkbenchPage` 携带 `nonce` `jumpPayload` 跳转不触发 `autoSeededVaultRef` 并发覆盖，直接高亮 `citationPreview`。
- **G8 证据池与重读：**跨库同名文件编号不冲突；`page_num=0` 不被判空丢弃，Markdown `Page 1` 正确解析为 `0` 且前端展示 `+1`；含 `|`/`()` 标题与 `memory_blocks` 兜底解析准确；重叠行段合并扩展区间且仅在全覆盖时替换 `snippet`；`mode="outline"` 无编号；`citation-read` 受授权/开关约束；越界编号不成链接。
- **G9 容错与并发锁：**单远端库超时不影响其余库作答；7 处 `console.py` 写接口与 `rename_vault_id` 高并发压测无配置覆盖丢失且授权/绑定同步迁移。
- **G10 历史与防复活：**落盘权限 `0600` 且不含证据正文；含敏感/`only_local` 库对话 0 文件落盘；已落盘普通对话 Turn 2 尝试混入敏感库返回 403；换模型后原对话禁止续问；在途流运行中执行 `POST /api/assistant/history/delete` 后，旧流结束不复活已删文件。

**真实模型评测（DeepSeek 与一个本地模型各跑 40 题：单库、跨库、无答案、多轮追问、需二次追查；每题 3 次取中位）：**
- **G11 路由与拒答：**首次工具调用命中预期库 ≥ 85%；无答案题明确声明未找到 ≥ 3/4。
- **G12 引用支持率：**单库题逐句引用支持率不低于 v0.5.23 两步流程同题基准（双人独立核验原文直接支持方计支持，分歧计不支持）。
- **G13 多跳收益：**「需二次追查」题（首检不含答案）答对率高于两步流程基准；否则判定两工具不足并将搜索工具提前。
- **G14 成本与延迟：**累计输入 token 中位 ≤ 3 万；云端模型 P90 耗时 ≤ 90 秒（本地模型记录基线）。阈值仅可在首轮评测前调整并写明依据。

---

## 7. 回滚

- 关闭 `console.json` 问答首页总开关：默认页瞬时恢复「知识库」，新对话与历史/重读接口返回不可用，检索调试页及其单库问答零影响。
- 网关新字段与请求 `omit_query` 均可选追加，老网关与老客户端自动忽略；历史文件位于独立子目录，可整体删除；内存降级缓存随重启清零。

---

## 8. 开工前验证项与主要风险

**开工前验证（步骤 V，抓包固化为回归夹具）：**
1. 采集 DeepSeek（含思考模式）与 Ollama 常用模型真实流式/非流式 `tool_calls` 分片形态及末尾 `finish_reason` 值。
2. 验证 DeepSeek 思考模式同轮回传 `reasoning_content` 与跨用户轮剥离行为；测 Ollama 对 `tool_choice`、`max_tokens` 与空 `focus_terms` 的兼容性。
3. 验证不传 `tool_choice` 时提示词能否稳定引导两类模型自主调工具及伪标签拦截触发率。
4. 实测现网「公司知识库」网关 `/v1/context` 返回字段（是否含结构化 hits、是否消费 `focus_terms`）及 `/v1/read` 可用性与耗时分布，固化 `context_markdown` 与 `memory_blocks` 兜底样本。
5. 验证本机 Node v26 运行前端纯函数 TS 单测的导入与类型剥离兼容性。

**主要风险：**弱模型不调、乱调或输出伪标签（由伪标签拦截 + 降级路径 + 零调用分类提示兜底）；多轮 token 与耗时上升（由 2.2 万输入守卫、旧轮 `tool_result` 折叠、3000 字读取上限及 G14 约束）；现网远端网关升级滞后（由 `undeclared` 确认 + 手填描述 + 反向剥离 Markdown 兜底解析保证一期可用）；全库枚举类问题一期答不全（文案明示，二期补 `/v1/search`）。

---

## 9. 为后续阶段预留

- 工具表采用宿主侧声明式注册与分发，二期接入 `kb_search` 或管理类操作（写前界面确认）无需改动核心循环状态机。
- 循环核心与 HTTP/SSE 传输层解耦，后续网关侧集中问答或飞书/企微/钉钉适配器接入时，仅需替换 `Principal` 身份映射来源即可复用。