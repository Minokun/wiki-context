/** Pure state-machine logic for cross-sensitive-pool mutex, citations, and retrieval notices. */

export interface VaultPoolEntry {
  id: string;
  name: string;
  kind: "local" | "remote";
  sensitive: boolean;
  llm_egress: "allow" | "only_local" | "forbid" | "undeclared" | "";
  authorized: boolean;
  probe_pending?: boolean;
  boot_eligible?: boolean;
}

/** True when a vault is authorized or in pre-selected fast-boot placeholder state while remote probe runs. */
export function isVaultPoolSelectable(
  v: Pick<VaultPoolEntry, "authorized" | "probe_pending" | "boot_eligible">,
): boolean {
  return Boolean(v.authorized || (v.probe_pending && v.boot_eligible));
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
    remote_probe_skipped?: boolean;
    vaults?: Record<string, { authorized?: boolean; boot_eligible?: boolean }>;
  } | null;
}

/** True when assistant API is supported, not forbidden, LLM is ready, and at least one vault is authorized or boot-eligible. */
export function shouldDefaultToAskTab(res: AssistantConfigCheckInput | null | undefined): boolean {
  return Boolean(
    res?.supported &&
      !res?.forbidden &&
      res?.config?.llm_ready &&
      Object.values(res?.config?.vaults || {}).some((v) =>
        Boolean(v?.authorized || (res?.config?.remote_probe_skipped && v?.boot_eligible)),
      ),
  );
}

/** Resolve boot or background-calibration tab without ever reversing "ask" -> "vaults". */
export function resolveBootOrCalibrationTab<
  T extends "ask" | "vaults" | "memory" | "network" | "access" | "workbench",
>(params: {
  currentTab: T;
  userNavigated: boolean;
  isInitialBoot: boolean;
  configRes: AssistantConfigCheckInput | null | undefined;
}): T {
  const { currentTab, userNavigated, isInitialBoot, configRes } = params;
  if (userNavigated) return currentTab;
  const askReady = shouldDefaultToAskTab(configRes);
  if (isInitialBoot) {
    return (askReady ? "ask" : "vaults") as T;
  }
  if (currentTab === "vaults" && askReady) {
    return "ask" as T;
  }
  return currentTab;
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

  // Keep selectable (authorized or boot-eligible pending) vaults, filtering out invalid/unauthorized ones.
  // Also ensure the active selection itself stays internally consistent with pool rules.
  const candidateSelected: VaultPoolEntry[] = [];
  for (const id of selectedIds) {
    const v = byId.get(id);
    if (!v || !isVaultPoolSelectable(v)) continue;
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

    if (!isVaultPoolSelectable(v)) {
      disabled = true;
      disabledReason = v.llm_egress === "forbid" ? "提供方禁止大模型访问 (forbid)" : "未授权开启";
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

/** Pick default selected authorized (or boot-eligible pending) vaults respecting cross-pool isolation. */
export function pickDefaultSelectedVaults(vaults: VaultPoolEntry[]): string[] {
  const authorized = vaults.filter((v) => isVaultPoolSelectable(v));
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

/** Reconcile active vault selection when assistantConfig updates, auto-including newly authorized vaults when compatible. */
export function reconcileVaultSelection(
  vaults: VaultPoolEntry[],
  prevSelectedIds: string[],
  knownSelectableIds: string[],
  options: { userTouchedSelection: boolean; isPersistedConversation: boolean },
): { selectedIds: string[]; nextKnownSelectableIds: string[] } {
  const currentSelectableIds = vaults.filter((v) => isVaultPoolSelectable(v)).map((v) => v.id);
  if (!options.userTouchedSelection && !options.isPersistedConversation) {
    return {
      selectedIds: pickDefaultSelectedVaults(vaults),
      nextKnownSelectableIds: currentSelectableIds,
    };
  }
  const knownSet = new Set(knownSelectableIds);
  const newlySelectableIds =
    !options.isPersistedConversation && knownSelectableIds.length > 0
      ? currentSelectableIds.filter((id) => !knownSet.has(id))
      : [];
  const candidateIds =
    newlySelectableIds.length > 0 ? Array.from(new Set([...prevSelectedIds, ...newlySelectableIds])) : prevSelectedIds;
  const nextState = computeVaultSelectionState(vaults, candidateIds, {
    isPersistedConversation: options.isPersistedConversation,
  });
  if (nextState.validSelectedIds.length === 0 && !options.userTouchedSelection) {
    return {
      selectedIds: pickDefaultSelectedVaults(vaults),
      nextKnownSelectableIds: currentSelectableIds,
    };
  }
  return {
    selectedIds: nextState.validSelectedIds,
    nextKnownSelectableIds: currentSelectableIds,
  };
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

export interface CitationDisplayPartition<T extends CitationLocatable & { n: number }> {
  cited: T[];
  uncited: T[];
  uncitedGroups: CitationVaultGroup<T>[];
  citedCount: number;
  uncitedCount: number;
}

/** Extract unique positive citation numbers `[n]` in first-appearance order, ignoring code and links/images. */
export function extractCitedNumbersInOrder(answerText: string): number[] {
  const raw = String(answerText || "");
  if (!raw) return [];
  const stripped = raw
    .replace(/```[\s\S]*?```/g, "")
    .replace(/~~~[\s\S]*?~~~/g, "")
    .replace(/`[^`\n]*`/g, "");
  const out: number[] = [];
  const seen = new Set<number>();
  const re = /\[(\d+)\]/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(stripped)) !== null) {
    const idx = m.index;
    const prev = idx > 0 ? stripped[idx - 1] : "";
    const next = stripped[idx + m[0].length] || "";
    if (prev === "!" || next === "(") continue;
    const n = Number(m[1]);
    if (Number.isInteger(n) && n > 0 && !seen.has(n)) {
      seen.add(n);
      out.push(n);
    }
  }
  return out;
}

/** Pin citations actually referenced in `answerText` (in first-appearance order) above unreferenced pool items. */
export function partitionCitationsForDisplay<T extends CitationLocatable & { n: number }>(
  citations: T[],
  answerText: string,
): CitationDisplayPartition<T> {
  if (!citations.length) {
    return { cited: [], uncited: [], uncitedGroups: [], citedCount: 0, uncitedCount: 0 };
  }
  const citedNums = extractCitedNumbersInOrder(answerText);
  if (citedNums.length === 0) {
    return {
      cited: [],
      uncited: [...citations],
      uncitedGroups: groupCitationsByVault(citations),
      citedCount: 0,
      uncitedCount: citations.length,
    };
  }
  const byNum = new Map<number, T[]>();
  for (const cit of citations) {
    const arr = byNum.get(cit.n);
    if (arr) {
      arr.push(cit);
    } else {
      byNum.set(cit.n, [cit]);
    }
  }
  const cited: T[] = [];
  const used = new Set<T>();
  for (const n of citedNums) {
    const matches = byNum.get(n);
    if (!matches) continue;
    for (const cit of matches) {
      if (!used.has(cit)) {
        used.add(cit);
        cited.push(cit);
      }
    }
  }
  const uncited = citations.filter((cit) => !used.has(cit));
  return {
    cited,
    uncited,
    uncitedGroups: groupCitationsByVault(uncited),
    citedCount: cited.length,
    uncitedCount: uncited.length,
  };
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
  const authVaults = vaults.filter((v) => isVaultPoolSelectable(v));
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
  if (!target || !isVaultPoolSelectable(target)) {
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

const FORCED_INCOMPLETE_SIGNALS = [
  "知识库中未找到",
  "不足以回答",
  "未能",
  "未完整",
  "证据不足",
];

/**
 * Show "带证据转入深研" only when retrieval_mode === "agent_forced" AND citations exist
 * AND either the answer was truncated or hit an incomplete/refusal signal (#57).
 */
export function shouldOfferDeepResearchEscalation(turn: {
  retrieval_mode?: string;
  citations?: unknown[];
  answer?: string;
  streaming?: boolean;
  meta?: { retrieval_mode?: string; truncated?: boolean };
}): boolean {
  if (turn.streaming) return false;
  const rmode = (turn.retrieval_mode || turn.meta?.retrieval_mode || "").trim();
  if (rmode !== "agent_forced") return false;
  if (!Array.isArray(turn.citations) || turn.citations.length === 0) return false;
  if (turn.meta?.truncated) return true;
  const ans = String(turn.answer || "");
  return FORCED_INCOMPLETE_SIGNALS.some((sig) => ans.includes(sig));
}

export interface ExtractedResearchPlan {
  title: string;
  outline: string[];
  sub_questions: { query: string; focus_terms?: string[] }[];
}

/** Extract editable Deep Research plan from turn meta or Stage 1 research_plan tool step. */
export function extractTurnResearchPlan(turn: {
  question?: string;
  toolSteps?: ToolStepLike[];
  meta?: {
    research_plan?: {
      title?: string;
      outline?: string[];
      sub_questions?: string[];
    };
  };
}): ExtractedResearchPlan | null {
  const metaPlan = turn.meta?.research_plan;
  const stepPlan = (turn.toolSteps || []).find(
    (s) => s.tool === "research_plan" && s.status === "done" && s.args,
  )?.args;
  const rawTitle = String(metaPlan?.title || stepPlan?.title || "").trim();
  const rawOutline = Array.isArray(metaPlan?.outline)
    ? metaPlan.outline
    : Array.isArray(stepPlan?.outline)
      ? (stepPlan.outline as unknown[])
      : [];
  const rawSqs = Array.isArray(metaPlan?.sub_questions)
    ? metaPlan.sub_questions
    : Array.isArray(stepPlan?.sub_questions)
      ? (stepPlan.sub_questions as unknown[])
      : [];
  const outline = rawOutline.map((x) => String(x || "").trim()).filter(Boolean).slice(0, 12);
  const sub_questions = rawSqs
    .map((x) => {
      if (typeof x === "string") {
        const q = x.trim();
        return q ? { query: q } : null;
      }
      if (x && typeof x === "object") {
        const obj = x as { query?: unknown; focus_terms?: unknown };
        const q = String(obj.query || "").trim();
        const ft = Array.isArray(obj.focus_terms)
          ? obj.focus_terms.map((t) => String(t || "").trim()).filter(Boolean).slice(0, 8)
          : undefined;
        return q ? { query: q, ...(ft && ft.length ? { focus_terms: ft } : {}) } : null;
      }
      return null;
    })
    .filter((x): x is { query: string; focus_terms?: string[] } => x !== null)
    .slice(0, 6);

  if (!rawTitle && outline.length === 0 && sub_questions.length === 0) {
    return null;
  }
  return {
    title: rawTitle || `${String(turn.question || "").trim().slice(0, 24)} 深度研究报告`,
    outline: outline.length > 0 ? outline : ["一、执行摘要", "二、核心事实与机制分析", "三、关键结论与建议"],
    sub_questions:
      sub_questions.length > 0
        ? sub_questions
        : [{ query: String(turn.question || "").trim() || "深度研究" }],
  };
}

export interface CitationBadgeInfo {
  kind: "pdf" | "image" | "office" | "wiki" | "memory" | "source";
  label: string;
}

const IMAGE_EXT_RE = /\.(png|jpe?g|webp|gif|bmp|svg)$/i;
const OFFICE_EXT_RE = /\.(docx?|pptx?|xlsx?)$/i;

/** Classify a citation's source path and layer into a concise UI badge. */
export function classifyCitationBadge(source: string, layer?: string): CitationBadgeInfo {
  const src = String(source || "").trim();
  const lyr = String(layer || "").trim().toLowerCase();
  if (lyr === "memory" || src.startsWith("补充/")) {
    return { kind: "memory", label: "记忆" };
  }
  if (lyr === "wiki" || src.startsWith("wiki/") || src.startsWith("知识库/")) {
    return { kind: "wiki", label: "知识页" };
  }
  if (/\.pdf$/i.test(src)) {
    return { kind: "pdf", label: "PDF" };
  }
  if (IMAGE_EXT_RE.test(src)) {
    return { kind: "image", label: "图片" };
  }
  if (OFFICE_EXT_RE.test(src)) {
    return { kind: "office", label: "文档" };
  }
  return { kind: "source", label: "原资料" };
}

export interface DocumentHighlightSplit {
  frontmatter: string;
  frontmatterLineCount: number;
  bodyStartLine: number;
  before: string;
  highlighted: string;
  after: string;
  hasHighlight: boolean;
}

/**
 * Strip leading YAML frontmatter only when `displayStartLine === 1` and split the body
 * into `before`, `highlighted`, and `after` using 1-based line numbers from the mirror/source.
 */
export function splitDocumentForHighlight(
  rawText: string,
  displayStartLine: number,
  highlightStart: number | null | undefined,
  highlightEnd: number | null | undefined,
): DocumentHighlightSplit {
  const normalized = String(rawText || "").replace(/\r\n?/g, "\n");
  const allLines = normalized ? normalized.split("\n") : [];
  let frontmatter = "";
  let frontmatterLineCount = 0;

  if (displayStartLine === 1 && allLines.length >= 3 && allLines[0] === "---") {
    for (let i = 1; i < allLines.length; i += 1) {
      if (allLines[i] === "---") {
        frontmatter = allLines.slice(1, i).join("\n").trim();
        let consumed = i + 1;
        while (consumed < allLines.length && allLines[consumed].trim() === "") {
          consumed += 1;
        }
        frontmatterLineCount = consumed;
        break;
      }
    }
  }

  const bodyLines = allLines.slice(frontmatterLineCount);
  const bodyStartLine = displayStartLine + frontmatterLineCount;
  const bodyEndLine = bodyStartLine + bodyLines.length - 1;

  if (
    bodyLines.length === 0 ||
    highlightStart === null ||
    highlightStart === undefined ||
    !Number.isFinite(Number(highlightStart))
  ) {
    return {
      frontmatter,
      frontmatterLineCount,
      bodyStartLine,
      before: bodyLines.join("\n"),
      highlighted: "",
      after: "",
      hasHighlight: false,
    };
  }

  const reqStart = Number(highlightStart);
  const reqEnd =
    highlightEnd !== null && highlightEnd !== undefined && Number.isFinite(Number(highlightEnd))
      ? Math.max(reqStart, Number(highlightEnd))
      : reqStart;

  if (reqEnd < bodyStartLine || reqStart > bodyEndLine) {
    return {
      frontmatter,
      frontmatterLineCount,
      bodyStartLine,
      before: bodyLines.join("\n"),
      highlighted: "",
      after: "",
      hasHighlight: false,
    };
  }

  const relStart = Math.max(0, reqStart - bodyStartLine);
  const relEnd = Math.min(bodyLines.length - 1, reqEnd - bodyStartLine);

  return {
    frontmatter,
    frontmatterLineCount,
    bodyStartLine,
    before: bodyLines.slice(0, relStart).join("\n"),
    highlighted: bodyLines.slice(relStart, relEnd + 1).join("\n"),
    after: bodyLines.slice(relEnd + 1).join("\n"),
    hasHighlight: true,
  };
}

/** True when vault pills should collapse into a compact single-row trigger + popover picker. */
export function shouldCollapseVaultScope(items: { name: string }[]): boolean {
  if (items.length > 4) return true;
  const totalChars = items.reduce((sum, item) => sum + String(item.name || "").trim().length, 0);
  return totalChars > 42;
}

export interface VaultScopeSummary {
  label: string;
  countBadge: string;
  tone: "default" | "empty" | "setup";
}

/** Format compact summary label and counter badge for the collapsed vault scope trigger. */
export function formatVaultScopeSummary(params: {
  authorized: { id: string; name: string }[];
  selectedIds: string[];
  setupNeededCount: number;
}): VaultScopeSummary {
  const { authorized, selectedIds, setupNeededCount } = params;
  if (authorized.length === 0) {
    return {
      label: "暂未开启知识库",
      countBadge: setupNeededCount > 0 ? `${setupNeededCount} 待配置` : "",
      tone: "setup",
    };
  }
  const nameById = new Map<string, string>();
  for (const item of authorized) {
    nameById.set(item.id, (item.name || item.id).trim() || item.id);
  }
  const count = selectedIds.length;
  if (count === 0) {
    return {
      label: "未选知识库",
      countBadge: `0/${authorized.length}`,
      tone: "empty",
    };
  }
  if (count === authorized.length && authorized.length > 1) {
    return {
      label: "全部知识库",
      countBadge: `${count}`,
      tone: "default",
    };
  }
  if (count === 1) {
    const id = selectedIds[0];
    return {
      label: nameById.get(id) || id,
      countBadge: authorized.length > 1 ? `1/${authorized.length}` : "",
      tone: "default",
    };
  }
  if (count === 2) {
    const first = nameById.get(selectedIds[0]) || selectedIds[0];
    const second = nameById.get(selectedIds[1]) || selectedIds[1];
    return {
      label: `${first}、${second}`,
      countBadge: `${count}/${authorized.length}`,
      tone: "default",
    };
  }
  return {
    label: "已选知识库",
    countBadge: `${count}/${authorized.length}`,
    tone: "default",
  };
}

/** Pick compatible vault IDs for "select all" respecting cross-pool and persistence isolation. */
export function pickCompatibleSelectAllVaults(
  vaults: VaultPoolEntry[],
  options?: { isPersistedConversation?: boolean },
): string[] {
  const isPersisted = Boolean(options?.isPersistedConversation);
  const selectable = vaults.filter(
    (v) => isVaultPoolSelectable(v) && !(isPersisted && isVaultSensitivePool(v)),
  );
  if (selectable.length === 0) return [];
  const candidateIds = pickDefaultSelectedVaults(selectable);
  return computeVaultSelectionState(vaults, candidateIds, options).validSelectedIds;
}

/** True when selecting the given vault alone is valid under current pool/persistence rules. */
export function canSelectSingleVault(
  vaults: VaultPoolEntry[],
  vaultId: string,
  options?: { isPersistedConversation?: boolean },
): boolean {
  return computeVaultSelectionState(vaults, [vaultId], options).validSelectedIds.includes(vaultId);
}
