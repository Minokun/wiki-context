/** Pure state-machine logic for cross-sensitive-pool mutex, citations, and retrieval notices. */

export interface VaultPoolEntry {
  id: string;
  name: string;
  kind: "local" | "remote";
  sensitive: boolean;
  llm_egress: "allow" | "only_local" | "forbid" | "undeclared" | "";
  authorized: boolean;
}

export interface VaultPoolItemStatus {
  disabled: boolean;
  disabledReason: string;
  isSensitivePool: boolean;
}

export interface VaultPoolSelectionState {
  perVault: Record<string, VaultPoolItemStatus>;
  validSelectedIds: string[];
  isIncognito: boolean;
}

export interface CitationLocatable {
  n: number;
  vault_id: string;
  vault_name?: string;
  layer: string;
  source: string;
  line_start?: number | null;
  line_end?: number | null;
  page_num?: number | null;
  note_id?: string;
  heading?: string;
  snippet?: string;
  errata_pins?: { note_id?: string; text: string }[];
}

export interface CitationVaultGroup<T extends CitationLocatable = CitationLocatable> {
  vaultId: string;
  vaultName: string;
  citations: T[];
}

export interface RetrievalNotice {
  label: string;
  suppressCitations: boolean;
  tone: "neutral" | "amber";
}

export interface ToolStepLike {
  round?: number;
  tool?: string;
  vault?: string;
  args?: Record<string, unknown>;
  status?: string;
  hits?: number;
  note?: string;
  error?: string;
}

export interface JumpPayloadOut {
  nonce: number;
  vaultId: string;
  query: string;
  source: string;
  lineStart: number | null;
  lineEnd: number | null;
  pageNum: number | null;
}

export interface AssistantConfigCheckInput {
  supported?: boolean;
  forbidden?: boolean;
  error?: string;
  config?: {
    llm_ready?: boolean;
    vaults?: Record<string, { authorized?: boolean }>;
  } | null;
}

/** True when assistant API is supported, not forbidden, LLM is ready, and at least one vault is authorized. */
export function shouldDefaultToAskTab(res: AssistantConfigCheckInput | null | undefined): boolean {
  return Boolean(
    res?.supported &&
      !res?.forbidden &&
      res?.config?.llm_ready &&
      Object.values(res?.config?.vaults || {}).some((v) => Boolean(v?.authorized)),
  );
}

/** Format 0-based jump payload location (pageNum + 1 or Lstart-end), never truthy-checking pageNum=0. */
export function formatJumpPayloadLocation(
  payload: Pick<JumpPayloadOut, "pageNum" | "lineStart" | "lineEnd">,
): string {
  if (payload.pageNum !== null && payload.pageNum !== undefined && Number.isFinite(Number(payload.pageNum))) {
    return `第 ${Number(payload.pageNum) + 1} 页`;
  }
  const start = payload.lineStart !== null && payload.lineStart !== undefined ? payload.lineStart : "?";
  const end = payload.lineEnd !== null && payload.lineEnd !== undefined ? payload.lineEnd : start;
  return `L${start}-${end}`;
}

/** True when a vault triggers sensitive/incognito isolation (local sensitive or remote sensitive/only_local). */
export function isVaultSensitivePool(v: VaultPoolEntry): boolean {
  if (v.sensitive) return true;
  return v.kind === "remote" && v.llm_egress === "only_local";
}

/** Compute per-vault enabled/disabled mutex state and incognito status cleanly. */
export function computeVaultSelectionState(
  vaults: VaultPoolEntry[],
  selectedIds: string[],
  options?: { isPersistedConversation?: boolean },
): VaultPoolSelectionState {
  const isPersisted = Boolean(options?.isPersistedConversation);
  const byId = new Map<string, VaultPoolEntry>();
  for (const v of vaults) {
    byId.set(v.id, v);
  }

  // Keep authorized selected vaults, filtering out invalid/unauthorized ones.
  // Also ensure the active selection itself stays internally consistent with pool rules.
  const candidateSelected: VaultPoolEntry[] = [];
  for (const id of selectedIds) {
    const v = byId.get(id);
    if (!v || !v.authorized) continue;
    if (isPersisted && isVaultSensitivePool(v)) continue;
    candidateSelected.push(v);
  }

  const validSelected: VaultPoolEntry[] = [];
  for (const v of candidateSelected) {
    const hasLocalSens = validSelected.some((x) => x.kind === "local" && x.sensitive);
    const hasRemoteSens = validSelected.some(
      (x) => x.kind === "remote" && (x.sensitive || x.llm_egress === "only_local"),
    );
    const hasAnyRemote = validSelected.some((x) => x.kind === "remote");

    if (v.kind === "local" && v.sensitive && (hasAnyRemote || hasRemoteSens)) continue;
    if (v.kind === "remote" && (hasLocalSens || hasRemoteSens)) continue;
    if (v.kind === "remote" && (v.sensitive || v.llm_egress === "only_local") && (hasLocalSens || hasAnyRemote)) {
      continue;
    }
    validSelected.push(v);
  }

  const selLocalSens = validSelected.some((x) => x.kind === "local" && x.sensitive);
  const selRemoteSens = validSelected.find(
    (x) => x.kind === "remote" && (x.sensitive || x.llm_egress === "only_local"),
  );
  const selOtherRemote = validSelected.some((x) => x.kind === "remote");
  const isIncognito = validSelected.some((x) => isVaultSensitivePool(x));

  const perVault: Record<string, VaultPoolItemStatus> = {};
  for (const v of vaults) {
    const sensPool = isVaultSensitivePool(v);
    let disabled = false;
    let disabledReason = "";

    if (!v.authorized) {
      disabled = true;
      disabledReason = v.llm_egress === "forbid" ? "提供方禁止外发 (forbid)" : "未授权开启";
    } else if (isPersisted && sensPool) {
      disabled = true;
      disabledReason = "已保存的普通对话不可混入敏感/仅本机库，请新建无痕对话";
    } else if (selLocalSens && v.kind === "remote") {
      disabled = true;
      disabledReason = "含敏感/仅本机库时不可跨池混问";
    } else if (selRemoteSens) {
      if (v.id !== selRemoteSens.id && (v.kind === "remote" || (v.kind === "local" && v.sensitive))) {
        disabled = true;
        disabledReason = "含敏感/仅本机库时不可跨池混问";
      }
    } else if (v.kind === "local" && v.sensitive && selOtherRemote) {
      disabled = true;
      disabledReason = "含敏感/仅本机库时不可跨池混问";
    } else if (v.kind === "remote" && sensPool && selOtherRemote) {
      disabled = true;
      disabledReason = "含敏感/仅本机库时不可跨池混问";
    }

    perVault[v.id] = {
      disabled,
      disabledReason,
      isSensitivePool: sensPool,
    };
  }

  return {
    perVault,
    validSelectedIds: validSelected.map((x) => x.id),
    isIncognito,
  };
}

/** Pick default selected authorized vaults respecting cross-pool isolation (prefers normal pool when available). */
export function pickDefaultSelectedVaults(vaults: VaultPoolEntry[]): string[] {
  const authorized = vaults.filter((v) => v.authorized);
  if (authorized.length === 0) return [];
  const normalPool = authorized.filter((v) => !isVaultSensitivePool(v));
  if (normalPool.length > 0) {
    return normalPool.map((v) => v.id);
  }
  const localSens = authorized.filter((v) => v.kind === "local");
  if (localSens.length > 0) {
    return localSens.map((v) => v.id);
  }
  return [authorized[0].id];
}

/** Format 0-based page_num -> 1-based human display, or Lstart-Lend line range cleanly. */
export function formatCitationLocation(cit: CitationLocatable): string {
  if (cit.page_num !== null && cit.page_num !== undefined && Number.isFinite(Number(cit.page_num))) {
    return `第 ${Number(cit.page_num) + 1} 页`;
  }
  if (cit.line_start !== null && cit.line_start !== undefined && Number.isFinite(Number(cit.line_start))) {
    const s = Number(cit.line_start);
    const e =
      cit.line_end !== null && cit.line_end !== undefined && Number.isFinite(Number(cit.line_end))
        ? Number(cit.line_end)
        : s;
    return e > s ? `L${s}-L${e}` : `L${s}`;
  }
  return "";
}

/** Group citations by vault_id preserving encounter order. */
export function groupCitationsByVault<T extends CitationLocatable>(citations: T[]): CitationVaultGroup<T>[] {
  const groups: CitationVaultGroup<T>[] = [];
  const byId = new Map<string, CitationVaultGroup<T>>();
  for (const cit of citations) {
    const vid = String(cit.vault_id || "default");
    let g = byId.get(vid);
    if (!g) {
      g = {
        vaultId: vid,
        vaultName: String(cit.vault_name || vid),
        citations: [],
      };
      byId.set(vid, g);
      groups.push(g);
    }
    g.citations.push(cit);
  }
  return groups;
}

/** Map backend done.retrieval_mode into explicit zero-call / degradation UI notices. */
export function getRetrievalModeNotice(retrievalMode?: string): RetrievalNotice | null {
  if (retrievalMode === "no_retrieval_first_turn") {
    return {
      label: "未检索知识库",
      suppressCitations: true,
      tone: "neutral",
    };
  }
  if (retrievalMode === "no_retrieval_followup") {
    return {
      label: "基于本对话上文作答（未新增检索）",
      suppressCitations: false,
      tone: "neutral",
    };
  }
  if (retrievalMode === "fallback") {
    return {
      label: "当前模型不支持自主检索（已切换全库检索汇总）",
      suppressCitations: false,
      tone: "amber",
    };
  }
  return null;
}

/** Format human-readable process line for a tool step event. */
export function formatToolStepSummary(step: ToolStepLike, vaultNames?: Record<string, string>): string {
  if (step.status === "note" && step.note) {
    return step.note;
  }
  const vid = String(step.vault || "");
  const vName = (vid && vaultNames?.[vid]) || vid || "知识库";
  const args = step.args || {};

  if (step.tool === "research_plan") {
    const sqs = Array.isArray(args.sub_questions) ? args.sub_questions : [];
    if (step.status === "running") {
      return "正在规划深度研究大纲与子课题...";
    }
    const cnt = sqs.length || (typeof step.hits === "number" ? step.hits : 0);
    return cnt > 0
      ? `研究规划完成：拆解为 ${cnt} 个子课题（${sqs.slice(0, 2).join("；")}${sqs.length > 2 ? "…" : ""}）`
      : "研究规划完成";
  }
  if (step.tool === "kb_context") {
    const q = String(args.question || args.query || "").trim();
    const hits = typeof step.hits === "number" ? `（命中 ${step.hits} 条）` : "";
    return q ? `检索「${vName}」：${q}${hits}` : `检索「${vName}」${hits}`;
  }
  if (step.tool === "kb_search") {
    const q = String(args.query || "").trim();
    const hits = typeof step.hits === "number" ? `（命中 ${step.hits} 条）` : "";
    return q ? `搜索「${vName}」关键词：${q}${hits}` : `搜索「${vName}」关键词${hits}`;
  }
  if (step.tool === "kb_read") {
    const src = String(args.source || "").trim() || "文档";
    const mode = String(args.mode || "lines");
    if (mode === "outline") {
      return `查看「${vName}」提纲：${src}`;
    }
    const pn = args.page_num;
    if (pn !== null && pn !== undefined && Number.isFinite(Number(pn))) {
      return `阅读「${vName}」${src} 第 ${Number(pn) + 1} 页`;
    }
    const st = args.start ?? args.start_line;
    const en = args.end ?? args.end_line;
    if (st !== null && st !== undefined) {
      return `阅读「${vName}」${src} L${st}${en ? `-${en}` : ""}`;
    }
    return `阅读「${vName}」${src}`;
  }
  if (step.tool) {
    return `调用工具 ${step.tool}`;
  }
  return "检索步骤";
}

export interface AtMentionMatch {
  start: number;
  end: number;
  query: string;
}

/** Detect an active `@vault` mention token immediately before `cursorPos` (not inside an email). */
export function extractAtMentionQuery(text: string, cursorPos: number): AtMentionMatch | null {
  const safeCursor = Math.max(0, Math.min(cursorPos, text.length));
  const before = text.slice(0, safeCursor);
  const atIdx = before.lastIndexOf("@");
  if (atIdx < 0) return null;
  // Require start of string or whitespace / punctuation before `@` (avoid emails like a@b.com)
  if (atIdx > 0 && !/[\s，。；、,.;:!?()（）【】[\]]/.test(before[atIdx - 1])) {
    return null;
  }
  const query = before.slice(atIdx + 1);
  if (/[\s\r\n]/.test(query)) return null;
  return { start: atIdx, end: safeCursor, query };
}

/** Filter authorized vaults matching `@query` by name or id (prefix matches first). */
export function filterMentionVaults<T extends VaultPoolEntry>(vaults: T[], query: string): T[] {
  const q = query.trim().toLowerCase();
  const authVaults = vaults.filter((v) => v.authorized);
  if (!q) return authVaults;
  const scored: { v: T; rank: number }[] = [];
  for (const v of authVaults) {
    const nameL = v.name.toLowerCase();
    const idL = v.id.toLowerCase();
    if (nameL.startsWith(q) || idL.startsWith(q)) {
      scored.push({ v, rank: 0 });
    } else if (nameL.includes(q) || idL.includes(q)) {
      scored.push({ v, rank: 1 });
    }
  }
  scored.sort((a, b) => a.rank - b.rank || a.v.name.localeCompare(b.v.name));
  return scored.map((x) => x.v);
}

/** Apply `@vault` selection respecting cross-sensitive-pool mutex & persisted-conversation isolation. */
export function applyVaultMentionSelection(
  vaults: VaultPoolEntry[],
  currentSelectedIds: string[],
  targetVaultId: string,
  options?: { isPersistedConversation?: boolean },
): { nextSelectedIds: string[]; blockedReason?: string } {
  const target = vaults.find((v) => v.id === targetVaultId);
  if (!target || !target.authorized) {
    return { nextSelectedIds: currentSelectedIds, blockedReason: "该知识库未授权" };
  }
  const isPersisted = Boolean(options?.isPersistedConversation);
  if (isPersisted && isVaultSensitivePool(target)) {
    return {
      nextSelectedIds: currentSelectedIds,
      blockedReason: "已落盘普通对话不可混入敏感或仅本机库，请新建无痕会话",
    };
  }
  const stateBefore = computeVaultSelectionState(vaults, currentSelectedIds, {
    isPersistedConversation: isPersisted,
  });
  const status = stateBefore.perVault[targetVaultId];
  if (status?.disabled) {
    // Switching cleanly to just the mentioned vault when compatible (not persisted-sensitive)
    const singleState = computeVaultSelectionState(vaults, [targetVaultId], {
      isPersistedConversation: isPersisted,
    });
    if (singleState.validSelectedIds.includes(targetVaultId)) {
      return { nextSelectedIds: singleState.validSelectedIds };
    }
    return { nextSelectedIds: currentSelectedIds, blockedReason: status.disabledReason || "跨敏感池互斥" };
  }
  const next = currentSelectedIds.includes(targetVaultId)
    ? currentSelectedIds
    : [...currentSelectedIds, targetVaultId];
  const stateAfter = computeVaultSelectionState(vaults, next, {
    isPersistedConversation: isPersisted,
  });
  return { nextSelectedIds: stateAfter.validSelectedIds };
}

/** Build jump payload preserving 0-based pageNum explicitly. */
export function buildWorkbenchJumpPayload(cit: CitationLocatable, query: string): JumpPayloadOut {
  return {
    nonce: Date.now() + Math.random(),
    vaultId: String(cit.vault_id || ""),
    query: String(query || ""),
    source: String(cit.source || ""),
    lineStart: cit.line_start !== null && cit.line_start !== undefined ? Number(cit.line_start) : null,
    lineEnd: cit.line_end !== null && cit.line_end !== undefined ? Number(cit.line_end) : null,
    pageNum: cit.page_num !== null && cit.page_num !== undefined ? Number(cit.page_num) : null,
  };
}

export interface VaultRoutingTooltipInput {
  id?: string;
  name?: string;
  domain_profile?: {
    domain?: string;
    entity_hints?: string[];
    query_tips?: string;
  } | null;
  manual_description?: string;
}

/** Build multi-line tooltip summarizing the vault routing context sent to the LLM. */
export function formatVaultRoutingTooltip(info: VaultRoutingTooltipInput): string {
  const title = (info.name || info.id || "").trim();
  const dp = info.domain_profile || {};
  const lines: string[] = [];
  if (title) lines.push(title);

  const domain = String(dp.domain || "").trim();
  if (domain) lines.push(`领域：${domain}`);

  const hints = Array.isArray(dp.entity_hints)
    ? dp.entity_hints.map((h) => String(h || "").trim()).filter(Boolean).slice(0, 6)
    : [];
  if (hints.length > 0) lines.push(`关键词：${hints.join("、")}`);

  const tips = String(dp.query_tips || "").trim();
  if (tips) lines.push(`检索提示：${tips}`);

  const manual = String(info.manual_description || "").trim();
  if (manual) lines.push(`补充说明：${manual}`);

  return lines.join("\n");
}
