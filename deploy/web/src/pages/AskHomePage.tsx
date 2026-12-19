import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  BookmarkPlus,
  BookOpen,
  Bot,
  Check,
  ChevronRight,
  Copy,
  Download,
  Edit3,
  ExternalLink,
  Eye,
  FileSearch,
  FileText,
  FolderOpen,
  Globe,
  History,
  Lock,
  PanelLeftClose,
  PanelLeftOpen,
  PanelRightClose,
  PanelRightOpen,
  Plus,
  RefreshCw,
  ScanEye,
  Search,
  Send,
  ShieldAlert,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Square,
  Trash2,
  X,
} from "lucide-react";
import { api } from "../api/client";
import { DingTalkConnectModal } from "../components/DingTalkConnectModal";
import { DocumentStudioPane } from "../components/DocumentStudioPane";
import { RemoteConfirmModal } from "../components/RemoteConfirmModal";
import { SafeMarkdownView } from "../components/SafeMarkdownView";
import { VisualAssetStrip } from "../components/VisualAssetStrip";
import { extractInlineVaultAssetKeys } from "../utils/assistantMarkdown";
import { makeCitationKey, useAgentChat } from "../hooks/useAgentChat";
import { copyToClipboard, openCitationViewerWindow, saveExportedFile } from "../platform/adapter";
import type {
  AgentCitation,
  AgentTurn,
  AssistantConfigResponse,
  DingTalkStatusResponse,
  ResearchPlan,
  WorkbenchJumpPayload,
} from "../types";
import {
  applyVaultMentionSelection,
  buildWorkbenchJumpPayload,
  classifyCitationBadge,
  extractAtMentionQuery,
  extractCitedNumbersInOrder,
  extractTurnResearchPlan,
  filterMentionVaults,
  formatCitationLocation,
  formatToolStepSummary,
  formatVaultRoutingTooltip,
  getRetrievalModeNotice,
  groupCitationsByVault,
  isVaultSensitivePool,
  partitionCitationsForDisplay,
  shouldOfferDeepResearchEscalation,
  type AtMentionMatch,
} from "../utils/assistantPoolRules";
import {
  isSparsePdfCitation,
  resolveAskLayoutMode,
  shouldOfferStudioHydration,
} from "../utils/documentStudio";

interface ResearchPlanEditorCardProps {
  heading: string;
  submitLabel: string;
  initialPlan: ResearchPlan;
  busy?: boolean;
  onSubmit: (plan: ResearchPlan) => void;
  onCancel: () => void;
}

const ResearchPlanEditorCard: React.FC<ResearchPlanEditorCardProps> = ({
  heading,
  submitLabel,
  initialPlan,
  busy = false,
  onSubmit,
  onCancel,
}) => {
  const [title, setTitle] = useState(initialPlan.title);
  const [outline, setOutline] = useState<string[]>(
    initialPlan.outline.length > 0 ? initialPlan.outline : ["一、执行摘要"],
  );
  const [subQuestions, setSubQuestions] = useState<
    { query: string; focusTermsText: string }[]
  >(
    initialPlan.sub_questions.length > 0
      ? initialPlan.sub_questions.map((sq) => ({
          query: sq.query,
          focusTermsText: (sq.focus_terms || []).join("，"),
        }))
      : [{ query: initialPlan.title, focusTermsText: "" }],
  );

  const handleConfirm = () => {
    const cleanTitle = title.trim().slice(0, 80) || "深度研究报告";
    const cleanOutline = outline
      .map((x) => x.trim().slice(0, 120))
      .filter(Boolean)
      .slice(0, 12);
    const cleanSqs = subQuestions
      .map((sq) => {
        const q = sq.query.trim().slice(0, 240);
        if (!q) return null;
        const ft = sq.focusTermsText
          .split(/[,，、;\n]+/)
          .map((t) => t.trim().slice(0, 40))
          .filter(Boolean)
          .slice(0, 8);
        return ft.length > 0 ? { query: q, focus_terms: ft } : { query: q };
      })
      .filter((x): x is { query: string; focus_terms?: string[] } => x !== null)
      .slice(0, 6);
    if (cleanOutline.length === 0 || cleanSqs.length === 0) return;
    onSubmit({
      title: cleanTitle,
      outline: cleanOutline,
      sub_questions: cleanSqs,
    });
  };

  return (
    <div className="space-y-2.5 rounded-xl border border-indigo-300/80 bg-indigo-50/50 p-3 text-xs dark:border-indigo-700/70 dark:bg-indigo-950/25">
      <div className="flex items-center justify-between gap-2">
        <span className="font-bold text-indigo-800 dark:text-indigo-200">{heading}</span>
        <button
          type="button"
          disabled={busy}
          onClick={onCancel}
          className="rounded p-0.5 text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
          title="收起/取消"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>

      <label className="block space-y-1">
        <span className="text-[11px] font-semibold text-[var(--ink-secondary)]">报告标题</span>
        <input
          type="text"
          maxLength={80}
          value={title}
          onChange={(e) => setTitle(e.target.value)}
          className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1 text-xs text-[var(--ink-primary)]"
        />
      </label>

      <div className="space-y-1">
        <div className="flex items-center justify-between">
          <span className="text-[11px] font-semibold text-[var(--ink-secondary)]">
            报告大纲（1–12 节）
          </span>
          {outline.length < 12 && (
            <button
              type="button"
              onClick={() => setOutline((prev) => [...prev, ""])}
              className="text-[11px] font-semibold text-indigo-600 hover:underline dark:text-indigo-300"
            >
              + 添加章节
            </button>
          )}
        </div>
        <div className="space-y-1">
          {outline.map((item, idx) => (
            <div key={`ol-${idx}`} className="flex items-center gap-1.5">
              <input
                type="text"
                maxLength={120}
                value={item}
                onChange={(e) =>
                  setOutline((prev) => prev.map((v, i) => (i === idx ? e.target.value : v)))
                }
                placeholder={`第 ${idx + 1} 节大纲标题`}
                className="min-w-0 flex-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-1 text-xs"
              />
              {outline.length > 1 && (
                <button
                  type="button"
                  onClick={() => setOutline((prev) => prev.filter((_, i) => i !== idx))}
                  className="rounded p-1 text-[var(--ink-muted)] hover:text-rose-600"
                  title="删除该节"
                >
                  <Trash2 className="h-3 w-3" />
                </button>
              )}
            </div>
          ))}
        </div>
      </div>

      <div className="space-y-1">
        <div className="flex items-center justify-between">
          <span className="text-[11px] font-semibold text-[var(--ink-secondary)]">
            检索子课题（1–6 条）
          </span>
          {subQuestions.length < 6 && (
            <button
              type="button"
              onClick={() =>
                setSubQuestions((prev) => [...prev, { query: "", focusTermsText: "" }])
              }
              className="text-[11px] font-semibold text-indigo-600 hover:underline dark:text-indigo-300"
            >
              + 添加子课题
            </button>
          )}
        </div>
        <div className="space-y-1.5">
          {subQuestions.map((sq, idx) => (
            <div
              key={`sq-${idx}`}
              className="space-y-1 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-2"
            >
              <div className="flex items-center gap-1.5">
                <input
                  type="text"
                  maxLength={240}
                  value={sq.query}
                  onChange={(e) =>
                    setSubQuestions((prev) =>
                      prev.map((v, i) => (i === idx ? { ...v, query: e.target.value } : v)),
                    )
                  }
                  placeholder={`检索子课题 ${idx + 1}`}
                  className="min-w-0 flex-1 rounded border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-1 text-xs"
                />
                {subQuestions.length > 1 && (
                  <button
                    type="button"
                    onClick={() => setSubQuestions((prev) => prev.filter((_, i) => i !== idx))}
                    className="rounded p-1 text-[var(--ink-muted)] hover:text-rose-600"
                    title="删除该子课题"
                  >
                    <Trash2 className="h-3 w-3" />
                  </button>
                )}
              </div>
              <input
                type="text"
                value={sq.focusTermsText}
                onChange={(e) =>
                  setSubQuestions((prev) =>
                    prev.map((v, i) =>
                      i === idx ? { ...v, focusTermsText: e.target.value } : v,
                    ),
                  )
                }
                placeholder="可选聚焦关键词（逗号分隔，最多 8 个）"
                className="w-full rounded border border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-2 py-0.5 text-[11px] text-[var(--ink-secondary)]"
              />
            </div>
          ))}
        </div>
      </div>

      <div className="flex items-center justify-end gap-2 pt-1">
        <button
          type="button"
          disabled={busy}
          onClick={onCancel}
          className="rounded-lg px-2.5 py-1 text-[11px] font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
        >
          取消
        </button>
        <button
          type="button"
          disabled={
            busy ||
            !outline.some((x) => x.trim().length > 0) ||
            !subQuestions.some((sq) => sq.query.trim().length > 0)
          }
          onClick={handleConfirm}
          className="rounded-lg bg-indigo-600 px-3 py-1 text-[11px] font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
        >
          {submitLabel}
        </button>
      </div>
    </div>
  );
};

interface AskHomePageProps {
  visible: boolean;
  refreshSignal: number;
  assistantConfig: AssistantConfigResponse | null;
  assistantSupported: boolean;
  assistantForbiddenReason: string;
  configLoading: boolean;
  onRefreshConfig: () => Promise<void>;
  onApplyAssistantConfig: (cfg: AssistantConfigResponse) => void;
  onOpenAgentConfig: () => void;
  onOpenVaultsPage: () => void;
  onJumpWorkbenchCitation: (payload: WorkbenchJumpPayload) => void;
  onToast: (kind: "success" | "error" | "info", msg: string) => void;
}

export const AskHomePage: React.FC<AskHomePageProps> = ({
  visible,
  refreshSignal,
  assistantConfig,
  assistantSupported,
  assistantForbiddenReason,
  configLoading,
  onRefreshConfig,
  onApplyAssistantConfig,
  onOpenAgentConfig,
  onOpenVaultsPage,
  onJumpWorkbenchCitation,
  onToast,
}) => {
  const {
    historyList,
    historyQuery,
    setHistoryQuery,
    activeConvId,
    isPersistedConv,
    isModelSwitchedHint,
    turns,
    askMode,
    setAskMode,
    planBeforeSearch,
    setPlanBeforeSearch,
    planning,
    pendingPlan,
    requestResearchPlan,
    cancelPendingPlan,
    poolEntries,
    poolSelection,
    selectedVaultIds,
    isIncognito,
    streaming,
    streamingConvId,
    activeCitationKey,
    citationReads,
    setActiveCitationKey,
    refreshHistory,
    toggleVault,
    selectVaultIdsDirectly,
    startNewChat,
    openConversation,
    renameConversation,
    deleteConversation,
    enableVault,
    confirmRemoteVault,
    saveRemoteDescription,
    resetToolCache,
    updateAssistantLlm,
    sendQuestion,
    retryTurn,
    stopStreaming,
    readCitation,
    ephemeralWsId,
    workspace,
    workspaceLoading,
    workspaceSaving,
    workspaceConflict,
    studioState,
    workbenchActive,
    openStudio,
    closeStudio,
    setStudioTab,
    refreshWorkspace,
    startSelectionRewrite,
    cancelSelectionRewrite,
    submitSelectionRewrite,
    saveWorkspaceBlocks,
    applyDiffHunk,
    rollbackWorkspaceRev,
    hydrateTurnToStudio,
    saveWorkspaceToWikiVault,
  } = useAgentChat({
    assistantConfig,
    assistantSupported,
    assistantForbiddenReason,
    configLoading,
    onRefreshConfig,
    onApplyAssistantConfig,
    onToast,
  });

  const [input, setInput] = useState("");
  const [leftOpen, setLeftOpen] = useState<boolean>(() => {
    try {
      const raw = typeof window !== "undefined" ? window.localStorage.getItem("wctx.ask.leftOpen") : null;
      return raw === null ? true : raw !== "false";
    } catch {
      return true;
    }
  });
  const [rightOpen, setRightOpen] = useState<boolean>(() => {
    try {
      const raw = typeof window !== "undefined" ? window.localStorage.getItem("wctx.ask.rightOpen") : null;
      return raw === null ? true : raw !== "false";
    } catch {
      return true;
    }
  });
  useEffect(() => {
    try {
      if (typeof window !== "undefined") window.localStorage.setItem("wctx.ask.leftOpen", String(leftOpen));
    } catch {
      // ignore storage errors
    }
  }, [leftOpen]);
  useEffect(() => {
    try {
      if (typeof window !== "undefined") window.localStorage.setItem("wctx.ask.rightOpen", String(rightOpen));
    } catch {
      // ignore storage errors
    }
  }, [rightOpen]);
  const [rightDockTab, setRightDockTab] = useState<"studio" | "citations">("citations");
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [viewportWidth, setViewportWidth] = useState<number>(() =>
    typeof window !== "undefined" ? window.innerWidth : 1440,
  );
  const [copiedTurnId, setCopiedTurnId] = useState("");
  const [exportingKey, setExportingKey] = useState("");
  const [togglingVid, setTogglingVid] = useState("");
  const [selectedTurnForCitations, setSelectedTurnForCitations] = useState("");
  const [showUncitedCitations, setShowUncitedCitations] = useState(false);
  const [editingPlanTurnId, setEditingPlanTurnId] = useState("");
  const [editingConvId, setEditingConvId] = useState("");
  const [editingTitle, setEditingTitle] = useState("");
  const [mentionMatch, setMentionMatch] = useState<AtMentionMatch | null>(null);
  const [mentionIdx, setMentionIdx] = useState(0);
  const [dingtalkStatus, setDingtalkStatus] = useState<DingTalkStatusResponse | null>(null);
  const [useDingtalkLive, setUseDingtalkLive] = useState(false);
  const [dingtalkModalOpen, setDingtalkModalOpen] = useState(false);

  const refreshDingtalkStatus = () => {
    void api
      .getDingTalkStatus()
      .then((st) => setDingtalkStatus(st))
      .catch(() => setDingtalkStatus(null));
  };

  useEffect(() => {
    refreshDingtalkStatus();
  }, []);
  const [llmModalOpen, setLlmModalOpen] = useState(false);
  const [llmMode, setLlmMode] = useState<"inherit" | "custom">("inherit");
  const [llmProtocol, setLlmProtocol] = useState<"openai" | "anthropic">("openai");
  const [llmBaseUrl, setLlmBaseUrl] = useState("");
  const [llmModel, setLlmModel] = useState("");
  const [llmApiKey, setLlmApiKey] = useState("");
  const [llmClearKey, setLlmClearKey] = useState(false);
  const [llmDisableThinking, setLlmDisableThinking] = useState(false);
  const [llmSaving, setLlmSaving] = useState(false);
  const [llmTesting, setLlmTesting] = useState(false);
  const [llmTestMsg, setLlmTestMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [llmSupportsVision, setLlmSupportsVision] = useState(false);
  const [llmVlmMode, setLlmVlmMode] = useState<string>("inherit_compiler");
  const [modalState, setModalState] = useState<{
    open: boolean;
    mode: "confirm" | "description";
    vaultId: string;
    vaultName: string;
    initialDesc: string;
  }>({ open: false, mode: "confirm", vaultId: "", vaultName: "", initialDesc: "" });
  const [saveTurn, setSaveTurn] = useState<AgentTurn | null>(null);
  const [saveVaultId, setSaveVaultId] = useState("");
  const [saveMode, setSaveMode] = useState<"wiki_note" | "memory">("wiki_note");
  const [saveMemoryKind, setSaveMemoryKind] = useState("insight");
  const [saveTitle, setSaveTitle] = useState("");
  const [saveSubmitting, setSaveSubmitting] = useState(false);

  const isComposingRef = useRef(false);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const llmDlgRef = useRef<HTMLDialogElement | null>(null);
  const saveDlgRef = useRef<HTMLDialogElement | null>(null);
  const messagesEndRef = useRef<HTMLDivElement | null>(null);
  const citationCardRefs = useRef<Record<string, HTMLDivElement | null>>({});

  const mentionCandidates = useMemo(() => {
    if (!mentionMatch) return [];
    return filterMentionVaults(poolEntries, mentionMatch.query).slice(0, 8);
  }, [mentionMatch, poolEntries]);

  useEffect(() => {
    const dlg = llmDlgRef.current;
    if (!dlg) return;
    if (llmModalOpen) {
      setLlmMode(assistantConfig?.llm_mode === "custom" ? "custom" : "inherit");
      setLlmProtocol(assistantConfig?.protocol === "anthropic" ? "anthropic" : "openai");
      setLlmBaseUrl(assistantConfig?.base_url || "");
      setLlmModel(assistantConfig?.model || "");
      setLlmApiKey("");
      setLlmClearKey(false);
      setLlmDisableThinking(Boolean(assistantConfig?.disable_thinking));
      setLlmSupportsVision(Boolean(assistantConfig?.supports_vision));
      setLlmVlmMode(String(assistantConfig?.vlm_mode || "inherit_compiler"));
      setLlmTestMsg(null);
      if (!dlg.open) dlg.showModal();
    } else if (dlg.open) {
      dlg.close();
    }
  }, [llmModalOpen, assistantConfig]);

  useEffect(() => {
    if (typeof window === "undefined") return;
    const onResize = () => setViewportWidth(window.innerWidth);
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  const layoutSpec = useMemo(
    () => resolveAskLayoutMode(viewportWidth, workbenchActive),
    [viewportWidth, workbenchActive],
  );

  const prevWorkbenchActiveRef = useRef(workbenchActive);
  useEffect(() => {
    if (!prevWorkbenchActiveRef.current && workbenchActive) {
      setRightDockTab("studio");
      if (layoutSpec.useDrawer) {
        setDrawerOpen(true);
      }
    }
    prevWorkbenchActiveRef.current = workbenchActive;
  }, [workbenchActive, layoutSpec.useDrawer]);

  useEffect(() => {
    if (!layoutSpec.useDrawer || !drawerOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setDrawerOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [layoutSpec.useDrawer, drawerOpen]);

  const handleSelectMentionVault = (vid: string, vname: string) => {
    const applied = applyVaultMentionSelection(poolEntries, selectedVaultIds, vid, {
      isPersistedConversation: isPersistedConv,
    });
    if (applied.blockedReason) {
      onToast("info", applied.blockedReason);
      return;
    }
    selectVaultIdsDirectly(applied.nextSelectedIds);
    if (mentionMatch) {
      const prefix = input.slice(0, mentionMatch.start);
      const suffix = input.slice(mentionMatch.end);
      const inserted = `@${vname} `;
      const nextVal = `${prefix}${inserted}${suffix}`;
      setInput(nextVal);
      setMentionMatch(null);
      setMentionIdx(0);
      requestAnimationFrame(() => {
        const el = textareaRef.current;
        if (el) {
          const pos = prefix.length + inserted.length;
          el.focus();
          el.setSelectionRange(pos, pos);
        }
      });
    } else {
      setMentionMatch(null);
    }
  };

  useEffect(() => {
    if (refreshSignal > 0) {
      void refreshHistory();
    }
  }, [refreshSignal, refreshHistory]);

  useEffect(() => {
    if (visible && streaming) {
      messagesEndRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
    }
  }, [turns, streaming, visible]);

  const vaultNames = useMemo(() => {
    const m: Record<string, string> = {};
    for (const v of poolEntries) {
      m[v.id] = v.name || v.id;
    }
    return m;
  }, [poolEntries]);

  const allVaultItems = useMemo(() => {
    const vmap = assistantConfig?.vaults || {};
    return Object.entries(vmap).map(([id, info]) => ({ id, info }));
  }, [assistantConfig]);

  const localVaultItems = useMemo(
    () => allVaultItems.filter((x) => x.info.kind !== "remote"),
    [allVaultItems],
  );

  useEffect(() => {
    const dlg = saveDlgRef.current;
    if (!dlg) return;
    if (saveTurn) {
      if (!dlg.open) dlg.showModal();
    } else if (dlg.open) {
      dlg.close();
    }
  }, [saveTurn]);

  const handleExportReport = async (turn: AgentTurn, format: "md" | "docx") => {
    const k = `${turn.id}:${format}`;
    setExportingKey(k);
    try {
      const { blob, filename } = await api.exportAssistantReport({
        title: (turn.question || "深度研究报告").trim().slice(0, 48),
        question: turn.question,
        markdown: turn.answer,
        citations: turn.citations,
        format,
      });
      const res = await saveExportedFile(blob, filename, format);
      if (res.saved) {
        const savedName = res.path ? res.path.split(/[/\\]/).pop() || filename : filename;
        onToast("success", `已导出 ${savedName}`);
      }
    } catch (err) {
      onToast("error", err instanceof Error ? err.message : String(err));
    } finally {
      setExportingKey("");
    }
  };

  const openSaveNoteModal = (turn: AgentTurn) => {
    const localIdSet = new Set(localVaultItems.map((x) => x.id));
    let defaultVid = "";
    for (const c of turn.citations || []) {
      if (localIdSet.has(c.vault_id)) {
        defaultVid = c.vault_id;
        break;
      }
    }
    if (!defaultVid) {
      for (const vid of selectedVaultIds) {
        if (localIdSet.has(vid)) {
          defaultVid = vid;
          break;
        }
      }
    }
    if (!defaultVid && localVaultItems.length > 0) {
      defaultVid = localVaultItems[0].id;
    }
    setSaveVaultId(defaultVid);
    setSaveMode("wiki_note");
    setSaveMemoryKind("insight");
    setSaveTitle((turn.question || "").trim().slice(0, 48) || "问答沉淀笔记");
    setSaveTurn(turn);
  };

  const authorizedVaultItems = useMemo(
    () =>
      allVaultItems.filter((x) =>
        Boolean(
          x.info.authorized ||
            (assistantConfig?.remote_probe_skipped && x.info.probe_pending && x.info.boot_eligible),
        ),
      ),
    [allVaultItems, assistantConfig?.remote_probe_skipped],
  );
  const setupNeededVaultItems = useMemo(
    () =>
      allVaultItems.filter(
        (x) =>
          !x.info.authorized &&
          !(assistantConfig?.remote_probe_skipped && x.info.probe_pending && x.info.boot_eligible),
      ),
    [allVaultItems, assistantConfig?.remote_probe_skipped],
  );
  const offlineOrBlockedRemoteItem = useMemo(
    () =>
      setupNeededVaultItems.find(
        (x) =>
          x.info.kind === "remote" &&
          (x.info.online === false || Boolean(x.info.online_error) || Boolean(x.info.blocked_reason)),
      ) || null,
    [setupNeededVaultItems],
  );

  // Determine which turn's citations show in the right panel
  const activeCitationTurn: AgentTurn | null = useMemo(() => {
    if (selectedTurnForCitations) {
      const found = turns.find((t) => t.id === selectedTurnForCitations && t.citations.length > 0);
      if (found) return found;
    }
    for (let i = turns.length - 1; i >= 0; i -= 1) {
      if (turns[i].citations.length > 0) return turns[i];
    }
    return null;
  }, [turns, selectedTurnForCitations]);

  const groupedCitations = useMemo(() => {
    if (!activeCitationTurn) return [];
    const notice = getRetrievalModeNotice(activeCitationTurn.retrieval_mode);
    if (notice?.suppressCitations) return [];
    return groupCitationsByVault(activeCitationTurn.citations);
  }, [activeCitationTurn]);

  const citationPartition = useMemo(() => {
    if (!activeCitationTurn) {
      return { cited: [] as AgentCitation[], uncited: [] as AgentCitation[], uncitedGroups: [], citedCount: 0, uncitedCount: 0 };
    }
    const notice = getRetrievalModeNotice(activeCitationTurn.retrieval_mode);
    if (notice?.suppressCitations) {
      return { cited: [] as AgentCitation[], uncited: [] as AgentCitation[], uncitedGroups: [], citedCount: 0, uncitedCount: 0 };
    }
    return partitionCitationsForDisplay(activeCitationTurn.citations, activeCitationTurn.answer || "");
  }, [activeCitationTurn]);

  useEffect(() => {
    setShowUncitedCitations(false);
  }, [activeCitationTurn?.turn_id]);

  const disabledPoolBanner = useMemo(() => {
    for (const v of poolEntries) {
      const st = poolSelection.perVault[v.id];
      if (v.authorized && st?.disabled && st.disabledReason) {
        return st.disabledReason;
      }
    }
    return "";
  }, [poolEntries, poolSelection.perVault]);

  const openCitationInViewer = (cit: AgentCitation, overrideSource?: string) => {
    const key = makeCitationKey(cit);
    setActiveCitationKey(key);
    const targetSource = (overrideSource || cit.source || "").trim();
    const isOriginSwitch = Boolean(overrideSource && overrideSource !== cit.source);
    void openCitationViewerWindow({
      vault_id: cit.vault_id,
      vault_name: cit.vault_name,
      source: targetSource,
      heading: isOriginSwitch ? "" : cit.heading,
      line_start: isOriginSwitch ? null : cit.line_start,
      line_end: isOriginSwitch ? null : cit.line_end,
      page_num: isOriginSwitch ? null : cit.page_num,
      n: cit.n,
      errata: isOriginSwitch ? [] : (cit.errata_pins || []).map((ep) => ep.text).filter(Boolean),
      origin_sources: isOriginSwitch ? [] : cit.origin_sources,
    }).then((opened) => {
      if (!opened) {
        onToast("info", "浏览器拦截了弹窗，已改在当前卡片内展开原文");
        void readCitation(
          isOriginSwitch
            ? {
                ...cit,
                layer: "primary",
                source: targetSource,
                line_start: null,
                line_end: null,
                page_num: null,
                heading: "",
              }
            : cit,
        );
      }
    });
  };

  const handleOpenSourceFileNative = async (cit: AgentCitation, overrideSource?: string) => {
    const targetSource = (overrideSource || cit.source || "").trim();
    if (!targetSource || targetSource.startsWith("补充/")) return;
    try {
      const res = await api.openAssistantSourceFile(cit.vault_id, targetSource);
      onToast("success", `已用系统默认程序打开：${res.file_name || targetSource.split("/").pop() || targetSource}`);
    } catch (err) {
      onToast("error", err instanceof Error ? err.message : String(err || "打开原文件失败"));
    }
  };

  const handleClickInlineCitation = (turnId: string, cit: AgentCitation) => {
    setSelectedTurnForCitations(turnId);
    setRightOpen(true);
    setRightDockTab("citations");
    if (layoutSpec.useDrawer) {
      setDrawerOpen(true);
    }
    const key = makeCitationKey(cit);
    setActiveCitationKey(key);
    void readCitation(cit);
    setTimeout(() => {
      citationCardRefs.current[key]?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }, 60);
  };

  const handleVlmDeepReadCitation = (cit: AgentCitation) => {
    const pageLabel =
      cit.page_num !== null && cit.page_num !== undefined
        ? `第 ${Number(cit.page_num) + 1} 页`
        : "关键页面";
    const prompt = `请调用视觉读图工具 (kb_inspect_visual) 深入查看知识库「${cit.vault_name || cit.vault_id}」中的 PDF 原件「${cit.source}」（${pageLabel}），识别其中可能缺失的文字、表格、尺寸参数或图示并给出完整解读。`;
    void sendQuestion(prompt, "fast", undefined, { explicitVisualFocus: true });
  };

  const handleSubmit = () => {
    const q = input.trim();
    if (!q || streaming || planning || (selectedVaultIds.length === 0 && !useDingtalkLive)) return;
    setInput("");
    setMentionMatch(null);
    if (askMode === "deep_research" && planBeforeSearch && selectedVaultIds.length > 0) {
      void requestResearchPlan(q).then((ok) => {
        if (!ok) {
          setInput((prev) => prev || q);
        }
      });
      return;
    }
    void sendQuestion(q, undefined, undefined, useDingtalkLive ? { useDingTalkLive: true } : undefined);
  };

  const handleCopyAnswer = async (turn: AgentTurn) => {
    if (!turn.answer) return;
    const ok = await copyToClipboard(turn.answer);
    if (ok) {
      setCopiedTurnId(turn.id);
      setTimeout(() => setCopiedTurnId(""), 1600);
      onToast("info", "已复制回答内容");
    }
  };

  const handleToggleEnableVault = async (vid: string, enable: boolean) => {
    setTogglingVid(vid);
    try {
      await enableVault(vid, enable);
    } finally {
      setTogglingVid("");
    }
  };

  // Blocked / Disabled states
  if (!assistantSupported) {
    return (
      <div className="flex flex-1 items-center justify-center p-6">
        <div className="max-w-md rounded-2xl border border-amber-200 bg-amber-50/80 p-5 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950/35 dark:text-amber-200">
          <div className="flex items-center gap-2 text-sm font-bold">
            <AlertTriangle className="h-4 w-4 shrink-0" />
            内置问答功能已禁用或后台版本过旧
          </div>
          <p className="mt-1.5 leading-relaxed opacity-90">
            请确认未在 <code className="font-mono">console.json</code> 禁用助手功能，或重启桌面端 / <code className="font-mono">wctx ui</code> 服务。
          </p>
        </div>
      </div>
    );
  }

  if (assistantForbiddenReason) {
    return (
      <div className="flex flex-1 items-center justify-center p-6">
        <div className="max-w-md rounded-2xl border border-rose-200 bg-rose-50/80 p-5 text-xs text-rose-900 dark:border-rose-800 dark:bg-rose-950/35 dark:text-rose-200">
          <div className="flex items-center gap-2 text-sm font-bold">
            <Lock className="h-4 w-4 shrink-0" />
            内置问答当前不可用
          </div>
          <p className="mt-1.5 leading-relaxed opacity-90">{assistantForbiddenReason}</p>
        </div>
      </div>
    );
  }

  const llmReady = Boolean(assistantConfig?.llm_ready);
  const activeModalVault = modalState.vaultId ? assistantConfig?.vaults?.[modalState.vaultId] : undefined;
  const localVaultOptions = useMemo(
    () => localVaultItems.map(({ id, info }) => ({ id, name: info.name || id })),
    [localVaultItems],
  );
  const hasStudioContent = Boolean(
    workspace && ((workspace.blocks?.length || 0) > 0 || (workspace.artifacts?.length || 0) > 0),
  );
  const citationsCount = activeCitationTurn?.citations.length || 0;
  const citedCount = citationPartition.citedCount;
  const citationsBadgeText =
    citedCount > 0 && citedCount < citationsCount ? `${citedCount}/${citationsCount}` : `${citationsCount}`;

  const renderCitationCard = (cit: AgentCitation, showVaultPill = false) => {
    const key = makeCitationKey(cit);
    const isActive = activeCitationKey === key;
    const loc = formatCitationLocation(cit);
    const liveRead = citationReads[key];
    const readRes = liveRead?.result;
    const badge = classifyCitationBadge(cit.source, cit.layer);
    const baseName = cit.source.split("/").pop() || cit.source;
    const vaultKind = assistantConfig?.vaults?.[cit.vault_id]?.kind;
    const canOpenNative =
      cit.layer !== "memory" && !cit.source.startsWith("补充/") && vaultKind !== "remote";
    const showVlmDeepRead = vaultKind !== "remote" && isSparsePdfCitation(cit);
    const originSources = Array.isArray(cit.origin_sources) ? cit.origin_sources.filter(Boolean) : [];
    const badgeCls =
      badge.kind === "pdf"
        ? "bg-rose-500/12 text-rose-700 dark:text-rose-300"
        : badge.kind === "image"
          ? "bg-emerald-500/12 text-emerald-700 dark:text-emerald-300"
          : badge.kind === "wiki"
            ? "bg-indigo-500/12 text-indigo-700 dark:text-indigo-300"
            : badge.kind === "memory"
              ? "bg-amber-500/12 text-amber-700 dark:text-amber-300"
              : "bg-[var(--bg-muted)] text-[var(--ink-secondary)]";
    return (
      <div
        key={`${key}-${cit.n}-${showVaultPill ? "cited" : "pool"}`}
        ref={(el) => {
          citationCardRefs.current[key] = el;
        }}
        className={`rounded-xl border p-2.5 text-xs transition-colors ${
          isActive
            ? "border-[var(--accent)] bg-[var(--bg-surface)] shadow-xs"
            : "border-[var(--border-default)] bg-[var(--bg-surface)] hover:border-[var(--accent)]/60"
        }`}
      >
        <div
          role="button"
          tabIndex={0}
          title="点击打开出处并定位原文"
          onClick={() => openCitationInViewer(cit)}
          onKeyDown={(e) => {
            if (e.key === "Enter" || e.key === " ") {
              e.preventDefault();
              openCitationInViewer(cit);
            }
          }}
          className="cursor-pointer rounded-lg outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent)]"
        >
          <div className="flex items-start justify-between gap-2">
            <div className="min-w-0 flex-1">
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="rounded bg-[var(--accent-soft)] px-1.5 py-0.5 font-mono text-[10px] font-bold text-[var(--accent)]">
                  [{cit.n}]
                </span>
                {showVaultPill && (
                  <span className="max-w-[120px] truncate rounded bg-cyan-500/12 px-1.5 py-0.5 text-[10px] font-semibold text-cyan-700 dark:text-cyan-300" title={cit.vault_name || cit.vault_id}>
                    {cit.vault_name || cit.vault_id}
                  </span>
                )}
                <span className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${badgeCls}`}>
                  {badge.label}
                </span>
                {loc && (
                  <span className="font-mono text-[10px] text-[var(--ink-muted)]">{loc}</span>
                )}
              </div>
              <div className="mt-1 truncate font-semibold text-[var(--ink-primary)] hover:text-[var(--accent)]" title={cit.source}>
                {baseName}
              </div>
              {baseName !== cit.source && (
                <div className="truncate font-mono text-[10px] text-[var(--ink-muted)]" title={cit.source}>
                  {cit.source}
                </div>
              )}
              {cit.heading && (
                <div className="truncate text-[11px] text-[var(--ink-secondary)]">{cit.heading}</div>
              )}
            </div>
          </div>

          {cit.snippet && !readRes && (
            <p className="mt-1.5 line-clamp-3 whitespace-pre-wrap text-[11px] leading-relaxed text-[var(--ink-secondary)]">
              {cit.snippet}
            </p>
          )}
        </div>

        {originSources.length > 0 && (
          <div className="mt-1.5 flex flex-wrap items-center gap-1 border-t border-[var(--border-subtle)]/70 pt-1.5">
            <span className="text-[10px] font-medium text-[var(--ink-muted)]">原资料:</span>
            {originSources.slice(0, 4).map((orig) => {
              const origName = orig.split("/").pop() || orig;
              return (
                <button
                  key={`${key}-orig-${orig}`}
                  type="button"
                  title={`直接查看原资料：${orig}`}
                  onClick={(e) => {
                    e.stopPropagation();
                    openCitationInViewer(cit, orig);
                  }}
                  className="max-w-[155px] truncate rounded-md border border-[var(--border-default)] bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[10px] font-medium text-[var(--ink-secondary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                >
                  {origName}
                </button>
              );
            })}
            {originSources.length > 4 && (
              <span className="text-[10px] text-[var(--ink-muted)]">+{originSources.length - 4}</span>
            )}
          </div>
        )}

        {cit.errata_pins && cit.errata_pins.length > 0 && (
          <div className="mt-1.5 space-y-1">
            {cit.errata_pins.map((ep, idx) => (
              <div
                key={`${key}-ep-${idx}`}
                className="rounded border border-amber-200 bg-amber-50/70 px-2 py-1 text-[10px] text-amber-900 dark:border-amber-800 dark:bg-amber-950/35 dark:text-amber-200"
              >
                [人工勘误] {ep.text}
              </div>
            ))}
          </div>
        )}

        {readRes && (
          <div className="mt-2 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-subtle)] p-2 text-[11px]">
            {readRes.status === "ok" ? (
              <div className="max-h-48 overflow-y-auto whitespace-pre-wrap font-mono text-[10.5px] leading-relaxed text-[var(--ink-primary)]">
                {readRes.content || readRes.text || "（空白片段）"}
              </div>
            ) : (
              <div className="text-rose-600 dark:text-rose-400">
                {readRes.error || "当前权限或网络状态不允许重读原文"}
              </div>
            )}
          </div>
        )}

        <div className="mt-2 flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border-subtle)] pt-1.5 text-[11px]">
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={liveRead?.loading}
              title="打开原文查看器并定位到引用出处"
              onClick={() => openCitationInViewer(cit)}
              className="inline-flex items-center gap-1 font-medium text-[var(--ink-secondary)] hover:text-[var(--accent)] disabled:opacity-50"
            >
              <Eye className="h-3 w-3" />
              <span>{liveRead?.loading ? "读取中..." : "查看出处"}</span>
            </button>
            {showVlmDeepRead && (
              <button
                type="button"
                disabled={streaming || planning}
                title="触发内置 VLM 视觉模型直接深读此 PDF 页面图"
                onClick={() => handleVlmDeepReadCitation(cit)}
                className="inline-flex items-center gap-1 rounded bg-indigo-500/12 px-1.5 py-0.5 text-[10.5px] font-semibold text-indigo-700 hover:bg-indigo-500/20 disabled:opacity-50 dark:text-indigo-300"
              >
                <ScanEye className="h-3 w-3" />
                <span>VLM 深读此页</span>
              </button>
            )}
            {canOpenNative && (
              <button
                type="button"
                title="使用系统默认程序打开原资料文件"
                onClick={() => void handleOpenSourceFileNative(cit)}
                className="inline-flex items-center gap-1 font-medium text-[var(--ink-secondary)] hover:text-[var(--accent)]"
              >
                <FolderOpen className="h-3 w-3" />
                <span>打开原文件</span>
              </button>
            )}
          </div>
          <button
            type="button"
            onClick={() =>
              onJumpWorkbenchCitation(
                buildWorkbenchJumpPayload(cit, activeCitationTurn?.question || ""),
              )
            }
            className="inline-flex items-center gap-1 font-medium text-[var(--accent)] hover:underline"
          >
            <span>检索测试</span>
            <ExternalLink className="h-3 w-3" />
          </button>
        </div>
      </div>
    );
  };

  const renderCitationsPanelBody = () => (
    <div className="flex-1 space-y-4 overflow-y-auto p-3">
      {groupedCitations.length === 0 ? (
        <div className="rounded-xl border border-dashed border-[var(--border-default)] px-3 py-8 text-center text-[11px] text-[var(--ink-muted)]">
          提问并引用资料后，这里将按知识库分组列出全部出处并支持重读原文。
        </div>
      ) : citationPartition.cited.length > 0 ? (
        <>
          <div className="space-y-2">
            <div className="flex items-center justify-between px-1 text-[11px] font-bold text-[var(--ink-primary)]">
              <span className="truncate">本轮引用出处</span>
              <span className="font-mono text-[var(--accent)]">{citationPartition.citedCount}</span>
            </div>
            <div className="space-y-2">
              {citationPartition.cited.map((cit) => renderCitationCard(cit, true))}
            </div>
          </div>

          {citationPartition.uncitedCount > 0 && (
            <div className="space-y-2 border-t border-[var(--border-subtle)] pt-2">
              <button
                type="button"
                onClick={() => setShowUncitedCitations((prev) => !prev)}
                className="flex w-full items-center justify-between rounded-lg px-1.5 py-1.5 text-[11px] font-semibold text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
              >
                <span className="inline-flex items-center gap-1">
                  <ChevronRight
                    className={`h-3.5 w-3.5 transition-transform ${showUncitedCitations ? "rotate-90" : ""}`}
                  />
                  <span>其余已检索证据 ({citationPartition.uncitedCount})</span>
                </span>
                <span className="text-[10px] font-normal text-[var(--ink-muted)]">
                  {showUncitedCitations ? "收起" : "展开"}
                </span>
              </button>
              {showUncitedCitations && (
                <div className="space-y-3">
                  {citationPartition.uncitedGroups.map((group) => (
                    <div key={group.vaultId} className="space-y-2">
                      <div className="flex items-center justify-between px-1 text-[11px] font-bold text-[var(--ink-secondary)]">
                        <span className="truncate">{group.vaultName}</span>
                        <span className="font-mono text-[var(--ink-muted)]">{group.citations.length}</span>
                      </div>
                      <div className="space-y-2">
                        {group.citations.map((cit) => renderCitationCard(cit, false))}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </>
      ) : (
        groupedCitations.map((group) => (
          <div key={group.vaultId} className="space-y-2">
            <div className="flex items-center justify-between px-1 text-[11px] font-bold text-[var(--ink-secondary)]">
              <span className="truncate">{group.vaultName}</span>
              <span className="font-mono text-[var(--ink-muted)]">{group.citations.length}</span>
            </div>
            <div className="space-y-2">
              {group.citations.map((cit) => renderCitationCard(cit, false))}
            </div>
          </div>
        ))
      )}
    </div>
  );

  const renderStudioPane = () => (
    <DocumentStudioPane
      workspace={workspace}
      convId={activeConvId || undefined}
      ephemeralWsId={ephemeralWsId || undefined}
      studioState={studioState}
      loading={workspaceLoading}
      saving={workspaceSaving}
      streaming={streaming}
      conflict={workspaceConflict}
      citations={activeCitationTurn?.citations || []}
      localVaults={localVaultOptions}
      onClose={() => {
        closeStudio();
        if (layoutSpec.useDrawer && !rightOpen) {
          setDrawerOpen(false);
        } else if (layoutSpec.useDrawer && rightOpen) {
          setRightDockTab("citations");
        }
      }}
      onSetTab={setStudioTab}
      onRefreshWorkspace={refreshWorkspace}
      onSaveBlocks={saveWorkspaceBlocks}
      onApplyDiffHunk={applyDiffHunk}
      onRollbackRev={rollbackWorkspaceRev}
      onStartSelectionRewrite={startSelectionRewrite}
      onCancelSelectionRewrite={cancelSelectionRewrite}
      onSubmitSelectionRewrite={submitSelectionRewrite}
      onSaveToWiki={saveWorkspaceToWikiVault}
      onClickCitation={(cit) =>
        handleClickInlineCitation(activeCitationTurn?.id || turns[turns.length - 1]?.id || "", cit)
      }
      onToast={onToast}
    />
  );

  return (
    <div className="relative flex min-h-0 flex-1 overflow-hidden bg-[var(--bg-surface)]">
      {/* Left Rail: Conversation History (240px full, or 48px collapsed strip at 1024-1367px when studio is open) */}
      {leftOpen && (
      <aside
        className={`hidden shrink-0 flex-col border-r border-[var(--border-default)] bg-[var(--bg-sidebar)] transition-[width] duration-150 md:flex ${
          layoutSpec.collapseLeftRail ? "w-[48px]" : "w-[240px]"
        }`}
      >
        {layoutSpec.collapseLeftRail ? (
          <div className="flex flex-1 flex-col items-center gap-2 py-2.5">
            <button
              type="button"
              title="新对话"
              onClick={() => startNewChat()}
              className="flex h-8 w-8 items-center justify-center rounded-lg bg-[var(--accent)] text-white shadow-2xs hover:bg-[var(--accent-hover)]"
            >
              <Plus className="h-4 w-4" />
            </button>
            <button
              type="button"
              title="收起工作台以展开历史列表"
              onClick={() => closeStudio()}
              className="flex h-8 w-8 items-center justify-center rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-secondary)] hover:text-[var(--accent)]"
            >
              <History className="h-4 w-4" />
            </button>
            <button
              type="button"
              title="收起对话栏"
              aria-label="收起对话栏"
              onClick={() => setLeftOpen(false)}
              className="flex h-8 w-8 items-center justify-center rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
            >
              <PanelLeftClose className="h-4 w-4" />
            </button>
            {isIncognito && (
              <span
                title="当前为无痕会话"
                className="flex h-7 w-7 items-center justify-center rounded-lg bg-amber-500/15 text-amber-700 dark:text-amber-300"
              >
                <ShieldAlert className="h-3.5 w-3.5" />
              </span>
            )}
          </div>
        ) : (
          <>
            <div className="flex items-center justify-between gap-2 border-b border-[var(--border-subtle)] px-3 py-2.5">
              <div className="flex items-center gap-1.5 text-xs font-bold text-[var(--ink-primary)]">
                <History className="h-3.5 w-3.5 text-[var(--accent)]" />
                <span>对话历史</span>
              </div>
              <div className="flex items-center gap-1">
                <button
                  type="button"
                  onClick={() => startNewChat()}
                  className="inline-flex items-center gap-1 rounded-lg bg-[var(--accent)] px-2.5 py-1 text-[11px] font-semibold text-white shadow-2xs hover:bg-[var(--accent-hover)]"
                >
                  <Plus className="h-3 w-3" />
                  新对话
                </button>
                <button
                  type="button"
                  title="收起对话列表"
                  aria-label="收起对话列表"
                  onClick={() => setLeftOpen(false)}
                  className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
                >
                  <PanelLeftClose className="h-3.5 w-3.5" />
                </button>
              </div>
            </div>

            {isIncognito && (
              <div className="mx-2.5 mt-2.5 rounded-xl border border-amber-200 bg-amber-50/80 px-2.5 py-2 text-[11px] text-amber-900 dark:border-amber-800/70 dark:bg-amber-950/30 dark:text-amber-200">
                <div className="flex items-center gap-1.5 font-semibold">
                  <ShieldAlert className="h-3.5 w-3.5 shrink-0" />
                  <span>当前为无痕会话</span>
                </div>
                <p className="mt-0.5 leading-relaxed opacity-90">
                  含敏感或仅本机库，对话与检索词不保存至本机历史文件。
                </p>
              </div>
            )}

            <div className="px-2.5 pt-2">
              <div className="flex items-center gap-1.5 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-1 focus-within:border-[var(--accent)]">
                <Search className="h-3 w-3 shrink-0 text-[var(--ink-muted)]" />
                <input
                  type="text"
                  value={historyQuery}
                  onChange={(e) => setHistoryQuery(e.target.value)}
                  placeholder="搜索历史标题或提问..."
                  className="min-w-0 flex-1 bg-transparent text-[11px] text-[var(--ink-primary)] placeholder:text-[var(--ink-muted)] focus:outline-none"
                />
                {historyQuery && (
                  <button
                    type="button"
                    aria-label="清空历史搜索"
                    onClick={() => setHistoryQuery("")}
                    className="text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
                  >
                    <X className="h-3 w-3" />
                  </button>
                )}
              </div>
            </div>

        <div className="flex-1 space-y-1 overflow-y-auto p-2.5">
          {historyList.length === 0 ? (
            <div className="rounded-xl border border-dashed border-[var(--border-default)] px-3 py-6 text-center text-[11px] text-[var(--ink-muted)]">
              {historyQuery.trim() ? "未找到匹配的对话记录" : "暂无已保存的普通对话"}
            </div>
          ) : (
            historyList.map((conv) => {
              const isSelected = activeConvId === conv.id;
              const isLiveStreaming = streaming && streamingConvId === conv.id;
              const isEditing = editingConvId === conv.id;
              const modelDiff =
                assistantConfig &&
                (conv.model_signature?.model !== assistantConfig.model ||
                  conv.model_signature?.base_url?.replace(/\/+$/, "") !==
                    assistantConfig.base_url?.replace(/\/+$/, ""));
              return (
                <div
                  key={conv.id}
                  className={`group flex items-start justify-between gap-1 rounded-xl border px-2.5 py-2 text-left transition-colors ${
                    isSelected
                      ? "border-[var(--accent)]/50 bg-[var(--accent-soft)]/50"
                      : "border-transparent hover:border-[var(--border-subtle)] hover:bg-[var(--bg-surface)]"
                  }`}
                >
                  {isEditing ? (
                    <form
                      className="flex min-w-0 flex-1 items-center gap-1"
                      onSubmit={(e) => {
                        e.preventDefault();
                        void (async () => {
                          const ok = await renameConversation(conv.id, editingTitle);
                          if (ok) {
                            setEditingConvId("");
                            setEditingTitle("");
                          }
                        })();
                      }}
                    >
                      <input
                        type="text"
                        autoFocus
                        maxLength={60}
                        value={editingTitle}
                        onChange={(e) => setEditingTitle(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Escape") {
                            setEditingConvId("");
                            setEditingTitle("");
                          }
                        }}
                        className="min-w-0 flex-1 rounded border border-[var(--accent)] bg-[var(--bg-surface)] px-1.5 py-0.5 text-xs text-[var(--ink-primary)] focus:outline-none"
                      />
                      <button
                        type="submit"
                        title="保存标题"
                        className="rounded p-1 text-emerald-600 hover:bg-emerald-500/10"
                      >
                        <Check className="h-3 w-3" />
                      </button>
                      <button
                        type="button"
                        title="取消"
                        onClick={() => {
                          setEditingConvId("");
                          setEditingTitle("");
                        }}
                        className="rounded p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)]"
                      >
                        <X className="h-3 w-3" />
                      </button>
                    </form>
                  ) : (
                    <>
                      <button
                        type="button"
                        onClick={() => void openConversation(conv.id)}
                        className="min-w-0 flex-1 text-left"
                      >
                        <div className="flex items-center gap-1.5">
                          {isLiveStreaming && (
                            <span className="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-emerald-500" />
                          )}
                          <span className="truncate text-xs font-semibold text-[var(--ink-primary)]">
                            {conv.title || "未命名对话"}
                          </span>
                        </div>
                        <div className="mt-1 flex flex-wrap items-center gap-1.5 text-[10px] text-[var(--ink-muted)]">
                          <span>{conv.turn_count} 轮</span>
                          {conv.model_signature?.model && (
                            <span className="truncate font-mono">{conv.model_signature.model}</span>
                          )}
                          {modelDiff && (
                            <span className="rounded bg-[var(--bg-muted)] px-1 text-[9px] text-[var(--ink-secondary)]">
                              已切模型
                            </span>
                          )}
                        </div>
                      </button>
                      <div className="mt-0.5 flex shrink-0 items-center gap-0.5 opacity-0 transition-opacity group-hover:opacity-100 focus-within:opacity-100">
                        <button
                          type="button"
                          title="重命名对话"
                          aria-label={`重命名对话 ${conv.title}`}
                          onClick={(e) => {
                            e.stopPropagation();
                            setEditingConvId(conv.id);
                            setEditingTitle(conv.title || "");
                          }}
                          className="rounded p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
                        >
                          <Edit3 className="h-3 w-3" />
                        </button>
                        <button
                          type="button"
                          title="删除对话"
                          aria-label={`删除对话 ${conv.title}`}
                          onClick={(e) => {
                            e.stopPropagation();
                            void deleteConversation(conv.id);
                          }}
                          className="rounded p-1 text-[var(--ink-muted)] hover:bg-rose-500/10 hover:text-rose-600"
                        >
                          <Trash2 className="h-3 w-3" />
                        </button>
                      </div>
                    </>
                  )}
                </div>
              );
            })
          )}
        </div>
          </>
        )}
      </aside>
      )}

      {/* Center Stage: Chat Thread + Scope Bar + Composer */}
      <main className="flex min-w-0 flex-1 flex-col overflow-hidden">
        {/* Top Strip */}
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-subtle)] bg-[var(--bg-subtle)]/70 px-4 py-2">
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <button
              type="button"
              title={leftOpen ? "收起左侧对话栏" : "展开左侧对话栏"}
              aria-label={leftOpen ? "收起左侧对话栏" : "展开左侧对话栏"}
              onClick={() => {
                if (!leftOpen) {
                  setLeftOpen(true);
                  if (layoutSpec.collapseLeftRail) closeStudio();
                } else {
                  setLeftOpen(false);
                }
              }}
              className="hidden items-center justify-center rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] p-1 text-[var(--ink-secondary)] hover:border-[var(--accent)] hover:text-[var(--ink-primary)] md:inline-flex"
            >
              {leftOpen ? <PanelLeftClose className="h-3.5 w-3.5" /> : <PanelLeftOpen className="h-3.5 w-3.5" />}
            </button>
            <span className="inline-flex items-center gap-1.5 font-bold text-[var(--ink-primary)]">
              <Bot className="h-4 w-4 text-[var(--accent)]" />
              跨库智能问答
            </span>
            {assistantConfig?.model ? (
              <button
                type="button"
                onClick={() => setLlmModalOpen(true)}
                title="点击配置或切换问答专用模型"
                className="inline-flex items-center gap-1 rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-0.5 font-mono text-[11px] text-[var(--ink-secondary)] hover:border-[var(--accent)]"
              >
                <SlidersHorizontal className="h-3 w-3 text-[var(--accent)]" />
                <span>{assistantConfig.model}</span>
                {assistantConfig.llm_mode === "custom" && (
                  <span className="rounded bg-[var(--accent-soft)] px-1 text-[10px] font-sans font-semibold text-[var(--accent)]">
                    专用
                  </span>
                )}
                {assistantConfig.is_local_llm && (
                  <span className="rounded bg-emerald-500/15 px-1 text-[10px] font-sans font-semibold text-emerald-700 dark:text-emerald-300">
                    本机回环
                  </span>
                )}
              </button>
            ) : (
              <button
                type="button"
                onClick={() => setLlmModalOpen(true)}
                className="inline-flex items-center gap-1 rounded-md border border-amber-300 bg-amber-50 px-2 py-0.5 text-[11px] font-semibold text-amber-800 dark:border-amber-700 dark:bg-amber-950/50 dark:text-amber-200"
              >
                <Sparkles className="h-3 w-3" />
                点击配置问答模型
              </button>
            )}

            {isIncognito && (
              <span className="inline-flex items-center gap-1 rounded-md border border-amber-300/70 bg-amber-500/10 px-2 py-0.5 text-[11px] font-semibold text-amber-800 dark:text-amber-300">
                <ShieldAlert className="h-3 w-3" />
                无痕会话 · 不保存历史
              </span>
            )}

            {assistantConfig?.tool_support_degraded && (
              <span className="inline-flex items-center gap-1.5 rounded-md border border-amber-300 bg-amber-50 px-2 py-0.5 text-[11px] text-amber-900 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-200">
                <span>当前模型已降级为固定检索</span>
                <button
                  type="button"
                  onClick={() => void resetToolCache()}
                  className="inline-flex items-center gap-0.5 font-semibold text-[var(--accent)] hover:underline"
                >
                  <RefreshCw className="h-3 w-3" />
                  重测工具调用
                </button>
              </span>
            )}
          </div>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => startNewChat()}
              className={`inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1 text-xs font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] ${
                leftOpen ? "md:hidden" : ""
              }`}
            >
              <Plus className="h-3.5 w-3.5" />
              新对话
            </button>
            <button
              type="button"
              onClick={() => {
                if (!dingtalkStatus?.authenticated || !dingtalkStatus.active_profile) {
                  setDingtalkModalOpen(true);
                  return;
                }
                setUseDingtalkLive((prev) => !prev);
              }}
              title={
                dingtalkStatus?.authenticated && dingtalkStatus.active_profile
                  ? `切换钉钉实时只读查询（${dingtalkStatus.active_corp_name || dingtalkStatus.active_profile}；开启后会话按敏感无痕处理）`
                  : "点击扫码连接钉钉（只读）"
              }
              className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-xs font-medium transition-colors ${
                useDingtalkLive && dingtalkStatus?.authenticated
                  ? "border-cyan-500/60 bg-cyan-500/15 text-cyan-700 dark:text-cyan-300"
                  : "border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
              }`}
            >
              <ShieldCheck className="h-3.5 w-3.5" />
              <span>
                {useDingtalkLive && dingtalkStatus?.authenticated
                  ? `钉钉实时 · ${dingtalkStatus.active_corp_name || "已开启"}`
                  : dingtalkStatus?.authenticated
                    ? "钉钉实时"
                    : "连接钉钉"}
              </span>
            </button>
            <button
              type="button"
              onClick={() => {
                if (layoutSpec.useDrawer) {
                  if (drawerOpen && rightDockTab === "studio" && workbenchActive) {
                    setDrawerOpen(false);
                  } else {
                    openStudio();
                    setRightDockTab("studio");
                    setDrawerOpen(true);
                  }
                } else if (workbenchActive) {
                  closeStudio();
                } else {
                  openStudio();
                  setRightDockTab("studio");
                }
              }}
              title={workbenchActive ? "收起活文档工作台" : "展开活文档工作台"}
              className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-xs font-medium transition-colors ${
                workbenchActive
                  ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                  : "border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
              }`}
            >
              <FileText className="h-3.5 w-3.5" />
              <span>工作台{hasStudioContent && workspace ? ` r${workspace.rev}` : ""}</span>
            </button>
            <button
              type="button"
              onClick={() => {
                if (layoutSpec.useDrawer) {
                  if (drawerOpen && rightDockTab === "citations") {
                    setDrawerOpen(false);
                  } else {
                    setRightOpen(true);
                    setRightDockTab("citations");
                    setDrawerOpen(true);
                  }
                } else if (layoutSpec.useRightTabs && workbenchActive) {
                  if (rightDockTab === "citations") {
                    closeStudio();
                    setRightOpen(false);
                  } else {
                    setRightOpen(true);
                    setRightDockTab("citations");
                  }
                } else {
                  setRightOpen((v) => !v);
                }
              }}
              title={
                (layoutSpec.useDrawer
                  ? drawerOpen && rightDockTab === "citations"
                  : layoutSpec.useRightTabs && workbenchActive
                    ? rightDockTab === "citations"
                    : rightOpen)
                  ? "收起出处面板"
                  : "展开出处面板"
              }
              className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1 text-xs font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
            >
              {(layoutSpec.useDrawer
                ? drawerOpen && rightDockTab === "citations"
                : layoutSpec.useRightTabs && workbenchActive
                  ? rightDockTab === "citations"
                  : rightOpen) ? (
                <PanelRightClose className="h-3.5 w-3.5" />
              ) : (
                <PanelRightOpen className="h-3.5 w-3.5" />
              )}
              <span>出处 ({citationsBadgeText})</span>
            </button>
          </div>
        </div>

        {/* Conversation Feed / Guidance */}
        <div className="flex-1 overflow-y-auto px-4 py-4 sm:px-6">
          {!configLoading && !llmReady ? (
            <div className="mx-auto mt-10 max-w-lg rounded-2xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-6 text-center">
              <Sparkles className="mx-auto h-7 w-7 text-[var(--accent)]" />
              <h2 className="mt-2.5 text-sm font-bold text-[var(--ink-primary)]">先配置问答与整理大模型</h2>
              <p className="mt-1 text-xs leading-relaxed text-[var(--ink-secondary)]">
                支持 DeepSeek、OpenAI 兼容接口及 Ollama 本机模型。配置完成并授权知识库后，即可跨库自主检索追查。
              </p>
              <button
                type="button"
                onClick={onOpenAgentConfig}
                className="mt-4 inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-4 py-2 text-xs font-semibold text-white hover:bg-[var(--accent-hover)]"
              >
                <Sparkles className="h-3.5 w-3.5" />
                配置大模型
              </button>
            </div>
          ) : !configLoading && allVaultItems.length === 0 ? (
            <div className="mx-auto mt-10 max-w-lg rounded-2xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-6 text-center">
              <BookOpen className="mx-auto h-7 w-7 text-[var(--accent)]" />
              <h2 className="mt-2.5 text-sm font-bold text-[var(--ink-primary)]">尚未接入任何知识库</h2>
              <p className="mt-1 text-xs leading-relaxed text-[var(--ink-secondary)]">
                前往「知识库」添加本地文件夹或连接团队远端网关，即可在这里一站式跨库问答。
              </p>
              <button
                type="button"
                onClick={onOpenVaultsPage}
                className="mt-4 inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-4 py-2 text-xs font-semibold text-white hover:bg-[var(--accent-hover)]"
              >
                前往知识库管理
              </button>
            </div>
          ) : turns.length === 0 ? (
            <div className="mx-auto mt-6 max-w-2xl space-y-5">
              <div className="text-center">
                <h2 className="text-base font-bold text-[var(--ink-primary)]">跨库智能问答助手</h2>
                <p className="mt-1 text-xs text-[var(--ink-secondary)]">
                  模型会自主选择下方已开启的知识库多轮检索与阅读原文，给出带出处的回答。
                </p>
              </div>

              {authorizedVaultItems.length === 0 && setupNeededVaultItems.length > 0 && (
                <div className="rounded-2xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4">
                  <div className="mb-2.5 flex items-center gap-1.5 text-xs font-bold text-[var(--ink-primary)]">
                    <ShieldCheck className="h-4 w-4 text-[var(--accent)]" />
                    请至少开启一个知识库的问答权限
                  </div>
                  <div className="space-y-2">
                    {setupNeededVaultItems.map(({ id, info }) => (
                      <div
                        key={id}
                        className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-2 text-xs"
                      >
                        <div className="min-w-0 flex-1">
                          <div className="flex items-center gap-1.5 font-semibold text-[var(--ink-primary)]">
                            {info.kind === "remote" && <Globe className="h-3.5 w-3.5 text-cyan-600" />}
                            {info.sensitive && <Lock className="h-3.5 w-3.5 text-amber-600" />}
                            <span>{info.name || id}</span>
                          </div>
                          {(info.blocked_reason || info.online_error) && (
                            <div className="mt-0.5 text-[11px] text-[var(--ink-muted)]">
                              {info.online_error || info.blocked_reason}
                            </div>
                          )}
                        </div>
                        {info.kind === "remote" && info.online === false ? (
                          <button
                            type="button"
                            onClick={onOpenVaultsPage}
                            className="rounded-lg border border-rose-300 bg-rose-50 px-2.5 py-1 text-[11px] font-semibold text-rose-700 hover:bg-rose-100 dark:border-rose-700 dark:bg-rose-950/40 dark:text-rose-200"
                          >
                            前往知识库管理
                          </button>
                        ) : info.llm_egress === "forbid" ? (
                          <span className="rounded bg-rose-500/10 px-2 py-0.5 text-[11px] font-semibold text-rose-600">
                            提供方禁止外发
                          </span>
                        ) : info.needs_undeclared_confirm && !info.blocked_reason?.includes("回环") ? (
                          <button
                            type="button"
                            onClick={() =>
                              setModalState({
                                open: true,
                                mode: "confirm",
                                vaultId: id,
                                vaultName: info.name || id,
                                initialDesc: info.manual_description || "",
                              })
                            }
                            className="rounded-lg bg-[var(--accent)] px-2.5 py-1 text-[11px] font-semibold text-white hover:bg-[var(--accent-hover)]"
                          >
                            确认外发并启用
                          </button>
                        ) : !info.blocked_reason || info.needs_reconfirm ? (
                          <button
                            type="button"
                            disabled={togglingVid === id}
                            onClick={() => void handleToggleEnableVault(id, true)}
                            className="rounded-lg bg-[var(--accent)] px-2.5 py-1 text-[11px] font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                          >
                            {togglingVid === id ? "开启中..." : info.needs_reconfirm ? "重新确认授权" : "开启问答"}
                          </button>
                        ) : null}
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          ) : (
            <div className="mx-auto max-w-3xl space-y-5">
              {turns.map((turn) => {
                const modeNotice = getRetrievalModeNotice(turn.retrieval_mode || turn.meta?.retrieval_mode);
                const suppress = Boolean(modeNotice?.suppressCitations);
                const finishedSteps = turn.toolSteps.filter((s) => s.status !== "running");
                const turnPlan = extractTurnResearchPlan(turn);
                const canEscalateDeepResearch = shouldOfferDeepResearchEscalation(turn);
                return (
                  <article key={turn.id} className="space-y-2.5">
                    {/* User Question */}
                    <div className="flex justify-end">
                      <div className="max-w-[85%] rounded-2xl rounded-tr-sm bg-[var(--accent)] px-3.5 py-2 text-[13px] font-medium text-white shadow-2xs">
                        {turn.question}
                      </div>
                    </div>

                    {/* Excluded remote notice */}
                    {turn.excluded_vaults && turn.excluded_vaults.length > 0 && (
                      <div className="rounded-xl border border-amber-200 bg-amber-50/70 px-3 py-1.5 text-[11px] text-amber-900 dark:border-amber-800 dark:bg-amber-950/35 dark:text-amber-200">
                        以下远端库本轮离线/不可用，已自动排除并基于其余库作答：
                        {turn.excluded_vaults.map((x) => `「${x.name}」`).join("、")}
                      </div>
                    )}

                    {/* Assistant Card */}
                    <div className="rounded-2xl border border-[var(--border-default)] bg-[var(--bg-subtle)]/50 p-3.5 space-y-2.5">
                      {/* Collapsible Agent Process */}
                      {turn.toolSteps.length > 0 && (
                        <details className="agent-trace-details rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs">
                          <summary className="flex cursor-pointer items-center justify-between gap-2 font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]">
                            <span className="flex items-center gap-1.5">
                              <ChevronRight className="h-3.5 w-3.5 transition-transform" />
                              <FileSearch className="h-3.5 w-3.5 text-[var(--accent)]" />
                              <span>
                                检索过程（{finishedSteps.filter((s) => s.tool).length} 次调用
                                {turn.streaming && !turn.answer ? "，执行中..." : ""}）
                              </span>
                            </span>
                            {turn.meta?.elapsed_ms ? (
                              <span className="font-mono text-[11px] text-[var(--ink-muted)]">
                                {(turn.meta.elapsed_ms / 1000).toFixed(1)}s
                              </span>
                            ) : null}
                          </summary>
                          <div className="mt-2 space-y-1 border-t border-[var(--border-subtle)] pt-2 text-[11px] text-[var(--ink-secondary)]">
                            {turn.toolSteps.map((st, idx) => (
                              <div key={`${turn.id}-st-${idx}`} className="flex items-center justify-between gap-2">
                                <span className="truncate">{formatToolStepSummary(st, vaultNames)}</span>
                                <span className="shrink-0 font-mono text-[10px] text-[var(--ink-muted)]">
                                  {st.status === "running"
                                    ? "检索中"
                                    : st.status === "skipped"
                                      ? "预算跳过"
                                      : st.error
                                        ? "失败"
                                        : "完成"}
                                </span>
                              </div>
                            ))}
                          </div>
                        </details>
                      )}

                      {/* Retrieval Mode Notice */}
                      {modeNotice && (
                        <div>
                          <span
                            className={`inline-flex items-center rounded-md px-2 py-0.5 text-[11px] font-medium ${
                              modeNotice.tone === "amber"
                                ? "border border-amber-300 bg-amber-50 text-amber-800 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-200"
                                : "border border-[var(--border-subtle)] bg-[var(--bg-surface)] text-[var(--ink-muted)]"
                            }`}
                          >
                            {modeNotice.label}
                          </span>
                        </div>
                      )}

                      {/* Thinking Indicator */}
                      {turn.thinking && !turn.answer && (
                        <div className="flex items-center gap-2 text-xs text-[var(--ink-muted)]">
                          <span className="h-2 w-2 animate-pulse rounded-full bg-[var(--accent)]" />
                          <span>正在深度分析证据...</span>
                        </div>
                      )}

                      {/* Answer Markdown */}
                      {turn.answer && (
                        <SafeMarkdownView
                          text={turn.answer}
                          citations={turn.citations}
                          suppressCitations={suppress}
                          streaming={turn.streaming}
                          onClickCitation={(cit) => handleClickInlineCitation(turn.id, cit)}
                        />
                      )}

                      {/* Replaced / Error notice */}
                      {turn.error && (
                        <div
                          className={`flex flex-wrap items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-xs ${
                            turn.error_code === "replaced"
                              ? "border border-amber-200 bg-amber-50 text-amber-800 dark:border-amber-800 dark:bg-amber-950/35 dark:text-amber-200"
                              : "border border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-800 dark:bg-rose-950/35 dark:text-rose-200"
                          }`}
                        >
                          <span className="min-w-0 flex-1 break-words">{turn.error}</span>
                          {!turn.streaming && !streaming && turn.error_code !== "replaced" && (
                            <button
                              type="button"
                              onClick={() => retryTurn(turn.id)}
                              className="inline-flex shrink-0 items-center gap-1 rounded-md border border-rose-300 bg-white/80 px-2 py-0.5 text-[11px] font-semibold text-rose-700 hover:bg-white dark:border-rose-700 dark:bg-rose-950/60 dark:text-rose-200 dark:hover:bg-rose-900/60"
                            >
                              <RefreshCw className="h-3 w-3" />
                              重试
                            </button>
                          )}
                        </div>
                      )}

                      {/* Inline Visual Assets from Citations */}
                      {!turn.streaming && turn.citations.length > 0 && !suppress && (
                        <VisualAssetStrip
                          citations={turn.citations}
                          suppress={suppress}
                          excludeKeys={extractInlineVaultAssetKeys(turn.answer, turn.citations)}
                          onJumpToCitation={(cit) => handleClickInlineCitation(turn.id, cit)}
                        />
                      )}

                      {/* Turn Footer Actions */}
                      {!turn.streaming && (turn.answer || (turn.citations.length > 0 && !suppress)) && (
                        <div className="flex flex-wrap items-center justify-between gap-2 pt-1 text-[11px] text-[var(--ink-muted)]">
                          <div className="flex flex-wrap items-center gap-2">
                            {turn.citations.length > 0 && !suppress && (
                              <button
                                type="button"
                                onClick={() => {
                                  setSelectedTurnForCitations(turn.id);
                                  setRightOpen(true);
                                  setRightDockTab("citations");
                                  if (layoutSpec.useDrawer) {
                                    setDrawerOpen(true);
                                  }
                                }}
                                className="font-medium text-[var(--accent)] hover:underline"
                              >
                                {(() => {
                                  const nums = new Set(extractCitedNumbersInOrder(turn.answer || ""));
                                  const hitN = turn.citations.filter((c) => nums.has(c.n)).length;
                                  return hitN > 0 && hitN < turn.citations.length
                                    ? `引用 ${hitN} 条（共检索 ${turn.citations.length} 条）`
                                    : `查看 ${turn.citations.length} 条出处`;
                                })()}
                              </button>
                            )}
                            {shouldOfferStudioHydration(turn) && (
                              <button
                                type="button"
                                disabled={workspaceLoading}
                                onClick={() => void hydrateTurnToStudio(turn)}
                                className="inline-flex items-center gap-1 rounded-md border border-[var(--accent)]/40 bg-[var(--accent-soft)] px-2 py-0.5 text-[10.5px] font-semibold text-[var(--accent)] hover:bg-[var(--accent)]/15 disabled:opacity-50"
                              >
                                <PanelRightOpen className="h-3 w-3" />
                                <span>在工作台打开</span>
                              </button>
                            )}
                            {(turn.mode === "deep_research" || turn.retrieval_mode === "deep_research") && (
                              <span className="inline-flex items-center gap-1 rounded-full bg-indigo-50 px-2 py-0.5 text-[10px] font-semibold text-indigo-700 dark:bg-indigo-950/60 dark:text-indigo-300">
                                <FileText className="h-2.5 w-2.5" />
                                深度报告
                              </span>
                            )}
                            {turnPlan && !streaming && !planning && (
                              <button
                                type="button"
                                onClick={() =>
                                  setEditingPlanTurnId((prev) => (prev === turn.id ? "" : turn.id))
                                }
                                className="inline-flex items-center gap-1 rounded-md border border-indigo-200 bg-indigo-50/70 px-2 py-0.5 text-[10px] font-semibold text-indigo-700 hover:bg-indigo-100 dark:border-indigo-700 dark:bg-indigo-950/40 dark:text-indigo-300"
                              >
                                <Edit3 className="h-2.5 w-2.5" />
                                修改大纲重跑
                              </button>
                            )}
                            {canEscalateDeepResearch && !streaming && !planning && (
                              <button
                                type="button"
                                onClick={() => {
                                  setAskMode("deep_research");
                                  if (planBeforeSearch) {
                                    void requestResearchPlan(turn.question);
                                  } else {
                                    void sendQuestion(turn.question, "deep_research");
                                  }
                                }}
                                className="inline-flex items-center gap-1 rounded-md border border-indigo-300 bg-indigo-600 px-2 py-0.5 text-[10px] font-semibold text-white hover:bg-indigo-700"
                              >
                                <Sparkles className="h-2.5 w-2.5" />
                                带证据转入深研
                              </button>
                            )}
                          </div>
                          {turn.answer && (
                            <div className="flex flex-wrap items-center gap-1.5">
                              <button
                                type="button"
                                disabled={exportingKey === `${turn.id}:md`}
                                onClick={() => void handleExportReport(turn, "md")}
                                title="导出为 Markdown 报告（含完整参考来源）"
                                className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 hover:bg-[var(--bg-muted)] hover:text-[var(--accent)] disabled:opacity-50"
                              >
                                <Download className="h-3 w-3" />
                                <span>MD</span>
                              </button>
                              <button
                                type="button"
                                disabled={exportingKey === `${turn.id}:docx`}
                                onClick={() => void handleExportReport(turn, "docx")}
                                title="导出为 Word (.docx) 报告（含完整参考来源）"
                                className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 hover:bg-[var(--bg-muted)] hover:text-[var(--accent)] disabled:opacity-50"
                              >
                                <FileText className="h-3 w-3" />
                                <span>Word</span>
                              </button>
                              <button
                                type="button"
                                onClick={() => openSaveNoteModal(turn)}
                                title="一键沉淀为知识库笔记或第 4 层记忆"
                                className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 hover:bg-[var(--bg-muted)] hover:text-[var(--accent)]"
                              >
                                <BookmarkPlus className="h-3 w-3" />
                                <span>沉淀</span>
                              </button>
                              <button
                                type="button"
                                onClick={() => void handleCopyAnswer(turn)}
                                className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
                              >
                                {copiedTurnId === turn.id ? (
                                  <Check className="h-3 w-3 text-emerald-600" />
                                ) : (
                                  <Copy className="h-3 w-3" />
                                )}
                                <span>复制</span>
                              </button>
                            </div>
                          )}
                        </div>
                      )}
                      {/* Inline Deep Research Outline Rerun Editor */}
                      {editingPlanTurnId === turn.id && turnPlan && !turn.streaming && (
                        <ResearchPlanEditorCard
                          heading="修改研究大纲与子课题后重跑（跳过 Stage 1）"
                          submitLabel="按此大纲重跑深研"
                          initialPlan={turnPlan}
                          busy={streaming || planning}
                          onCancel={() => setEditingPlanTurnId("")}
                          onSubmit={(editedPlan) => {
                            setEditingPlanTurnId("");
                            setAskMode("deep_research");
                            void sendQuestion(turn.question, "deep_research", editedPlan);
                          }}
                        />
                      )}
                    </div>
                  </article>
                );
              })}
              <div ref={messagesEndRef} />
            </div>
          )}
        </div>

        {/* Composer & Vault Pool Selector Footer */}
        <div className="border-t border-[var(--border-default)] bg-[var(--bg-subtle)]/60 px-4 py-3 sm:px-6">
          <div className="mx-auto max-w-3xl space-y-2.5">
            {/* Mode Toggle + Authorized Vault Selection Pills */}
            {allVaultItems.length > 0 && (
              <div className="space-y-1.5">
                <div className="flex flex-wrap items-center gap-1.5">
                  <div className="mr-1 inline-flex items-center rounded-full border border-[var(--border-default)] bg-[var(--bg-surface)] p-0.5 text-[11px]">
                    <button
                      type="button"
                      onClick={() => setAskMode("fast")}
                      className={`inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 font-semibold transition-colors ${
                        askMode === "fast"
                          ? "bg-[var(--accent)] text-white"
                          : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                      }`}
                    >
                      <Sparkles className="h-3 w-3" />
                      快速问答
                    </button>
                    <button
                      type="button"
                      onClick={() => setAskMode("deep_research")}
                      title="先拆解子课题并多轮跨库深检，输出带完整出处的长篇研究报告，支持导出 MD / Word"
                      className={`inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 font-semibold transition-colors ${
                        askMode === "deep_research"
                          ? "bg-indigo-600 text-white"
                          : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                      }`}
                    >
                      <FileText className="h-3 w-3" />
                      深度报告
                    </button>
                  </div>
                  {askMode === "deep_research" && (
                    <label
                      className="mr-1 inline-flex cursor-pointer items-center gap-1 rounded-full border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-0.5 text-[11px] font-medium text-[var(--ink-secondary)] hover:border-indigo-400"
                      title="开启后先生成大纲与子课题供确认或微调，再执行多轮检索与报告撰写"
                    >
                      <input
                        type="checkbox"
                        checked={planBeforeSearch}
                        onChange={(e) => setPlanBeforeSearch(e.target.checked)}
                        className="h-3 w-3 accent-indigo-600"
                      />
                      <span>先规划再检索</span>
                    </label>
                  )}
                  <span className="text-[11px] font-semibold text-[var(--ink-muted)]">检索范围：</span>
                  {authorizedVaultItems.map(({ id, info }) => {
                    const selected = selectedVaultIds.includes(id);
                    const pState = poolSelection.perVault[id];
                    const disabled = Boolean(pState?.disabled);
                    const entry = poolEntries.find((e) => e.id === id);
                    const isSensPool = entry ? isVaultSensitivePool(entry) : Boolean(info.sensitive);
                    return (
                      <button
                        key={id}
                        type="button"
                        disabled={disabled}
                        title={disabled ? pState?.disabledReason : formatVaultRoutingTooltip({ id, ...info })}
                        onClick={() => toggleVault(id)}
                        className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition-colors ${
                          selected
                            ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                            : disabled
                              ? "cursor-not-allowed border-[var(--border-subtle)] bg-[var(--bg-muted)]/60 text-[var(--ink-muted)] opacity-60"
                              : "border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-secondary)] hover:border-[var(--border-strong)]"
                        }`}
                      >
                        {info.kind === "remote" && <Globe className="h-3 w-3 shrink-0" />}
                        {isSensPool && <Lock className="h-3 w-3 shrink-0 text-amber-600" />}
                        <span>{info.name || id}</span>
                        {info.probe_pending && info.boot_eligible && (
                          <span className="rounded bg-amber-500/15 px-1 text-[10px] text-amber-700 dark:text-amber-300">
                            正在探测远端网关…
                          </span>
                        )}
                        {info.kind === "remote" && (
                          <span
                            role="button"
                            tabIndex={0}
                            title="查看远端画像 / 编辑补充描述"
                            onClick={(e) => {
                              e.stopPropagation();
                              setModalState({
                                open: true,
                                mode: "description",
                                vaultId: id,
                                vaultName: info.name || id,
                                initialDesc: info.manual_description || "",
                              });
                            }}
                            onKeyDown={(e) => {
                              if (e.key === "Enter" || e.key === " ") {
                                e.stopPropagation();
                                e.preventDefault();
                                setModalState({
                                  open: true,
                                  mode: "description",
                                  vaultId: id,
                                  vaultName: info.name || id,
                                  initialDesc: info.manual_description || "",
                                });
                              }
                            }}
                            className="ml-0.5 rounded p-0.5 text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
                          >
                            <Edit3 className="h-2.5 w-2.5" />
                          </span>
                        )}
                      </button>
                    );
                  })}

                  {/* Quick chips for un-enabled / undeclared vaults */}
                  {setupNeededVaultItems.map(({ id, info }) => {
                    const isForbid = info.llm_egress === "forbid";
                    const canConfirm = Boolean(info.needs_undeclared_confirm && !info.blocked_reason?.includes("回环"));
                    const canEnable = Boolean(!isForbid && (!info.blocked_reason || info.needs_reconfirm));
                    return (
                      <div
                        key={id}
                        className="inline-flex items-center gap-1 rounded-full border border-dashed border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-0.5 text-[11px] text-[var(--ink-muted)]"
                      >
                        <span>{info.name || id}</span>
                        {isForbid ? (
                          <span className="text-[10px] text-rose-500">禁止外发</span>
                        ) : canConfirm ? (
                          <button
                            type="button"
                            onClick={() =>
                              setModalState({
                                open: true,
                                mode: "confirm",
                                vaultId: id,
                                vaultName: info.name || id,
                                initialDesc: info.manual_description || "",
                              })
                            }
                            className="font-semibold text-[var(--accent)] hover:underline"
                          >
                            确认启用
                          </button>
                        ) : canEnable ? (
                          <button
                            type="button"
                            disabled={togglingVid === id}
                            onClick={() => void handleToggleEnableVault(id, true)}
                            className="font-semibold text-[var(--accent)] hover:underline disabled:opacity-50"
                          >
                            {togglingVid === id ? "..." : "开启"}
                          </button>
                        ) : (
                          <span
                            className={`text-[10px] ${info.kind === "remote" && info.online === false ? "font-semibold text-rose-500" : ""}`}
                            title={info.online_error || info.blocked_reason}
                          >
                            {info.kind === "remote" && info.online === false ? "离线" : "受限"}
                          </span>
                        )}
                      </div>
                    );
                  })}
                </div>

                {llmReady && authorizedVaultItems.length === 0 && offlineOrBlockedRemoteItem && (
                  <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-rose-200 bg-rose-50/70 px-3 py-1.5 text-[11px] text-rose-800 dark:border-rose-800 dark:bg-rose-950/35 dark:text-rose-200">
                    <span className="min-w-0 flex-1 truncate">
                      「{offlineOrBlockedRemoteItem.info.name || offlineOrBlockedRemoteItem.id}」不可用：
                      {offlineOrBlockedRemoteItem.info.online_error ||
                        offlineOrBlockedRemoteItem.info.blocked_reason}
                    </span>
                    <button
                      type="button"
                      onClick={onOpenVaultsPage}
                      className="shrink-0 font-semibold text-[var(--accent)] hover:underline"
                    >
                      前往知识库管理
                    </button>
                  </div>
                )}

                {disabledPoolBanner && (
                  <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-amber-700 dark:text-amber-300">
                    <span>{disabledPoolBanner}</span>
                    {isPersistedConv && (
                      <button
                        type="button"
                        onClick={() => startNewChat()}
                        className="font-semibold text-[var(--accent)] hover:underline"
                      >
                        新建无痕对话
                      </button>
                    )}
                  </div>
                )}
              </div>
            )}

            {isModelSwitchedHint && (
              <div className="mb-2 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-sky-200 bg-sky-50/80 px-3 py-1.5 text-[11px] text-sky-900 dark:border-sky-800 dark:bg-sky-950/35 dark:text-sky-200">
                <span>当前问答模型已切换为 {assistantConfig?.model}，继续追问将直接使用新模型。</span>
                <button
                  type="button"
                  onClick={() => startNewChat()}
                  className="font-semibold text-[var(--accent)] hover:underline"
                >
                  新建对话
                </button>
              </div>
            )}

            {pendingPlan && (
              <ResearchPlanEditorCard
                heading={`研究规划预览：${pendingPlan.question}`}
                submitLabel="确认规划并开始深研"
                initialPlan={pendingPlan.plan}
                busy={streaming || planning}
                onCancel={cancelPendingPlan}
                onSubmit={(confirmedPlan) => {
                  void sendQuestion(pendingPlan.question, "deep_research", confirmedPlan);
                }}
              />
            )}

            <div className="relative">
              {mentionMatch && mentionCandidates.length > 0 && (
                <div
                  role="listbox"
                  aria-label="选择知识库"
                  className="absolute bottom-full left-0 z-20 mb-1.5 w-72 overflow-hidden rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] py-1 shadow-xl"
                >
                  <div className="border-b border-[var(--border-subtle)] px-2.5 py-1 text-[10px] font-semibold text-[var(--ink-muted)]">
                    @快捷指定知识库（↑↓ 选择，Enter 确认）
                  </div>
                  {mentionCandidates.map((v, idx) => {
                    const isSensInPersisted = isPersistedConv && isVaultSensitivePool(v);
                    const isActive = idx === mentionIdx;
                    return (
                      <button
                        key={v.id}
                        type="button"
                        disabled={isSensInPersisted}
                        onMouseDown={(e) => {
                          e.preventDefault();
                          handleSelectMentionVault(v.id, v.name);
                        }}
                        className={`flex w-full items-center justify-between gap-2 px-2.5 py-1.5 text-left text-xs ${
                          isSensInPersisted
                            ? "cursor-not-allowed opacity-50"
                            : isActive
                              ? "bg-[var(--accent-soft)] text-[var(--ink-primary)]"
                              : "text-[var(--ink-secondary)] hover:bg-[var(--bg-subtle)]"
                        }`}
                      >
                        <span className="truncate font-medium">{v.name}</span>
                        <span className="shrink-0 text-[10px] text-[var(--ink-muted)]">
                          {isSensInPersisted
                            ? "需新建无痕会话"
                            : selectedVaultIds.includes(v.id)
                              ? "已选"
                              : v.kind === "remote"
                                ? "远端"
                                : "本地"}
                        </span>
                      </button>
                    );
                  })}
                </div>
              )}

              <div className="flex items-end gap-2 rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-2 shadow-2xs focus-within:border-[var(--accent)]">
                <textarea
                  ref={textareaRef}
                  rows={2}
                  value={input}
                  onChange={(e) => {
                    const val = e.target.value;
                    setInput(val);
                    if (!isComposingRef.current) {
                      const pos = e.target.selectionStart ?? val.length;
                      const m = extractAtMentionQuery(val, pos);
                      setMentionMatch(m);
                      setMentionIdx(0);
                    }
                  }}
                  onClick={(e) => {
                    const pos = e.currentTarget.selectionStart ?? input.length;
                    setMentionMatch(extractAtMentionQuery(input, pos));
                  }}
                  onCompositionStart={() => {
                    isComposingRef.current = true;
                  }}
                  onCompositionEnd={(e) => {
                    isComposingRef.current = false;
                    const pos = e.currentTarget.selectionStart ?? e.currentTarget.value.length;
                    setMentionMatch(extractAtMentionQuery(e.currentTarget.value, pos));
                    setMentionIdx(0);
                  }}
                  onKeyDown={(e) => {
                    if (isComposingRef.current) return;
                    if (mentionMatch && mentionCandidates.length > 0) {
                      if (e.key === "ArrowDown") {
                        e.preventDefault();
                        setMentionIdx((prev) => (prev + 1) % mentionCandidates.length);
                        return;
                      }
                      if (e.key === "ArrowUp") {
                        e.preventDefault();
                        setMentionIdx((prev) => (prev - 1 + mentionCandidates.length) % mentionCandidates.length);
                        return;
                      }
                      if (e.key === "Enter" || e.key === "Tab") {
                        e.preventDefault();
                        const pick = mentionCandidates[mentionIdx] || mentionCandidates[0];
                        if (pick) handleSelectMentionVault(pick.id, pick.name);
                        return;
                      }
                      if (e.key === "Escape") {
                        e.preventDefault();
                        setMentionMatch(null);
                        return;
                      }
                    }
                    if (e.key === "Enter" && !e.shiftKey) {
                      e.preventDefault();
                      handleSubmit();
                    }
                  }}
                  disabled={!llmReady || (selectedVaultIds.length === 0 && !useDingtalkLive) || planning}
                  placeholder={
                    !llmReady
                      ? "请先配置大模型后再提问..."
                      : selectedVaultIds.length === 0 && !useDingtalkLive
                        ? "请先在上方勾选或开启至少一个知识库，或开启钉钉实时..."
                        : planning
                          ? "正在生成深度研究规划..."
                          : useDingtalkLive
                            ? "已开启钉钉实时（敏感无痕）：可直接查 @我、未读、群消息或 AI 搜问..."
                            : "输入问题，支持 @库名 快捷指定知识库；Enter 发送、Shift+Enter 换行..."
                  }
                  className="max-h-36 min-h-[44px] flex-1 resize-none bg-transparent px-2 py-1 text-[13px] text-[var(--ink-primary)] placeholder:text-[var(--ink-muted)] focus:outline-none disabled:cursor-not-allowed disabled:opacity-60"
                />
                {streaming || planning ? (
                  <button
                    type="button"
                    onClick={stopStreaming}
                    className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded-xl bg-rose-600 px-3.5 text-xs font-semibold text-white hover:bg-rose-700"
                  >
                    <Square className="h-3.5 w-3.5" />
                    停止
                  </button>
                ) : (
                  <button
                    type="button"
                    disabled={!input.trim() || !llmReady || (selectedVaultIds.length === 0 && !useDingtalkLive)}
                    onClick={handleSubmit}
                    className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded-xl bg-[var(--accent)] px-3.5 text-xs font-semibold text-white hover:bg-[var(--accent-hover)] disabled:cursor-not-allowed disabled:opacity-45"
                  >
                    <Send className="h-3.5 w-3.5" />
                    {askMode === "deep_research" && planBeforeSearch ? "生成规划" : "发送"}
                  </button>
                )}
              </div>
            </div>
          </div>
        </div>
      </main>

      {/* Right Panels: Three-tier Responsive Layout */}
      {/* Tier 1 (< 1024px): Slide-over Drawer */}
      {layoutSpec.useDrawer && drawerOpen && (
        <>
          <div
            aria-hidden="true"
            onClick={() => setDrawerOpen(false)}
            className="fixed inset-0 z-30 bg-black/40 backdrop-blur-[1px]"
          />
          <aside
            role="dialog"
            aria-label="工作台与出处抽屉"
            className="fixed inset-y-0 right-0 z-40 flex w-[min(94vw,460px)] flex-col border-l border-[var(--border-default)] bg-[var(--bg-sidebar)] shadow-2xl"
          >
            <div className="flex items-center justify-between border-b border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-3 py-2">
              <div className="inline-flex rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] p-0.5 text-xs">
                <button
                  type="button"
                  onClick={() => {
                    openStudio();
                    setRightDockTab("studio");
                  }}
                  className={`rounded-md px-2.5 py-1 font-semibold ${
                    rightDockTab === "studio"
                      ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                      : "text-[var(--ink-secondary)]"
                  }`}
                >
                  活文档工作台
                </button>
                <button
                  type="button"
                  onClick={() => setRightDockTab("citations")}
                  className={`rounded-md px-2.5 py-1 font-semibold ${
                    rightDockTab === "citations"
                      ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                      : "text-[var(--ink-secondary)]"
                  }`}
                >
                  出处核验 ({citationsBadgeText})
                </button>
              </div>
              <button
                type="button"
                aria-label="关闭抽屉"
                onClick={() => setDrawerOpen(false)}
                className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
              {rightDockTab === "studio" ? renderStudioPane() : renderCitationsPanelBody()}
            </div>
          </aside>
        </>
      )}

      {/* Tier 2 (1024px - 1367px): Tabbed Dock when Studio is active, or Citation Rail */}
      {!layoutSpec.useDrawer && layoutSpec.useRightTabs && (workbenchActive || rightOpen) && (
        <aside
          className={`flex shrink-0 flex-col border-l border-[var(--border-default)] bg-[var(--bg-sidebar)] ${
            workbenchActive ? "w-[440px]" : "w-[320px]"
          }`}
        >
          {workbenchActive ? (
            <>
              <div className="flex items-center justify-between border-b border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-3 py-1.5 text-xs">
                <div className="inline-flex rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] p-0.5">
                  <button
                    type="button"
                    onClick={() => setRightDockTab("studio")}
                    className={`rounded-md px-2.5 py-1 text-[11px] font-semibold ${
                      rightDockTab === "studio"
                        ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                        : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                    }`}
                  >
                    活文档工作台
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setRightOpen(true);
                      setRightDockTab("citations");
                    }}
                    className={`rounded-md px-2.5 py-1 text-[11px] font-semibold ${
                      rightDockTab === "citations"
                        ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                        : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                    }`}
                  >
                    出处核验 ({citationsBadgeText})
                  </button>
                </div>
                <button
                  type="button"
                  title="收起右侧面板"
                  aria-label="收起右侧面板"
                  onClick={() => {
                    closeStudio();
                    setRightOpen(false);
                  }}
                  className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
                >
                  <PanelRightClose className="h-3.5 w-3.5" />
                </button>
              </div>
              <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
                {rightDockTab === "studio" ? renderStudioPane() : renderCitationsPanelBody()}
              </div>
            </>
          ) : (
            <>
              <div className="flex items-center justify-between border-b border-[var(--border-subtle)] px-3.5 py-2.5">
                <div className="flex items-center gap-1.5 text-xs font-bold text-[var(--ink-primary)]">
                  <BookOpen className="h-3.5 w-3.5 text-[var(--accent)]" />
                  <span>出处与原文核验</span>
                </div>
                <div className="flex items-center gap-1.5">
                  <span className="rounded bg-[var(--bg-muted)] px-1.5 py-0.5 font-mono text-[11px] text-[var(--ink-secondary)]">
                    {citationsCount} 条
                  </span>
                  <button
                    type="button"
                    title="收起出处面板"
                    aria-label="收起出处面板"
                    onClick={() => setRightOpen(false)}
                    className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
                  >
                    <PanelRightClose className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
              {renderCitationsPanelBody()}
            </>
          )}
        </aside>
      )}

      {/* Tier 3 (>= 1368px): Comfortable Side-by-Side Split */}
      {!layoutSpec.useDrawer && !layoutSpec.useRightTabs && workbenchActive && (
        <aside className="flex w-[420px] shrink-0 flex-col border-l border-[var(--border-default)] bg-[var(--bg-surface)] xl:w-[460px]">
          {renderStudioPane()}
        </aside>
      )}
      {!layoutSpec.useDrawer && !layoutSpec.useRightTabs && rightOpen && (
        <aside className="flex w-[300px] shrink-0 flex-col border-l border-[var(--border-default)] bg-[var(--bg-sidebar)] xl:w-[320px]">
          <div className="flex items-center justify-between border-b border-[var(--border-subtle)] px-3.5 py-2.5">
            <div className="flex items-center gap-1.5 text-xs font-bold text-[var(--ink-primary)]">
              <BookOpen className="h-3.5 w-3.5 text-[var(--accent)]" />
              <span>出处与原文核验</span>
            </div>
            <div className="flex items-center gap-1.5">
              <span className="rounded bg-[var(--bg-muted)] px-1.5 py-0.5 font-mono text-[11px] text-[var(--ink-secondary)]">
                {citationsCount} 条
              </span>
              <button
                type="button"
                title="收起出处面板"
                aria-label="收起出处面板"
                onClick={() => setRightOpen(false)}
                className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
              >
                <PanelRightClose className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>
          {renderCitationsPanelBody()}
        </aside>
      )}

      {/* Native <dialog> Modal for Undeclared Confirmation & Manual Description */}
      <RemoteConfirmModal
        open={modalState.open}
        mode={modalState.mode}
        vaultId={modalState.vaultId}
        vaultName={modalState.vaultName}
        gatewayModelBase={assistantConfig?.base_url}
        gatewayModelName={assistantConfig?.model}
        domainProfile={activeModalVault?.domain_profile}
        initialDescription={modalState.initialDesc}
        onClose={() => setModalState((prev) => ({ ...prev, open: false }))}
        onConfirmAndEnable={async (vid) => {
          await confirmRemoteVault(vid);
        }}
        onSaveDescription={saveRemoteDescription}
      />

      <dialog
        ref={llmDlgRef}
        onCancel={(e) => {
          e.preventDefault();
          setLlmModalOpen(false);
        }}
        onClick={(e) => {
          if (e.target === llmDlgRef.current) setLlmModalOpen(false);
        }}
        className="m-auto w-[min(92vw,460px)] rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-0 text-[var(--ink-primary)] shadow-2xl backdrop:bg-black/40"
      >
        <div className="flex items-center justify-between border-b border-[var(--border-subtle)] px-4 py-3">
          <div className="flex items-center gap-2 text-sm font-bold">
            <SlidersHorizontal className="h-4 w-4 text-[var(--accent)]" />
            <span>问答专用模型配置</span>
          </div>
          <button
            type="button"
            onClick={() => setLlmModalOpen(false)}
            className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="space-y-3 p-4 text-xs">
          <div className="grid grid-cols-2 gap-2">
            <button
              type="button"
              onClick={() => setLlmMode("inherit")}
              className={`rounded-xl border px-3 py-2 text-left transition-colors ${
                llmMode === "inherit"
                  ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                  : "border-[var(--border-default)] bg-[var(--bg-subtle)] text-[var(--ink-secondary)]"
              }`}
            >
              <div className="font-bold">复用整理模型</div>
              <div className="mt-0.5 text-[11px] opacity-80">跟随全局默认大模型配置</div>
            </button>
            <button
              type="button"
              onClick={() => setLlmMode("custom")}
              className={`rounded-xl border px-3 py-2 text-left transition-colors ${
                llmMode === "custom"
                  ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                  : "border-[var(--border-default)] bg-[var(--bg-subtle)] text-[var(--ink-secondary)]"
              }`}
            >
              <div className="font-bold">问答专用模型</div>
              <div className="mt-0.5 text-[11px] opacity-80">独立配置问答协议与模型</div>
            </button>
          </div>

          {llmMode === "custom" && (
            <div className="space-y-2.5 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-subtle)]/60 p-3">
              <div className="grid grid-cols-2 gap-2">
                <label className="space-y-1">
                  <span className="block font-semibold text-[var(--ink-secondary)]">协议</span>
                  <select
                    value={llmProtocol}
                    onChange={(e) => setLlmProtocol(e.target.value === "anthropic" ? "anthropic" : "openai")}
                    className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs"
                  >
                    <option value="openai">OpenAI 兼容</option>
                    <option value="anthropic">Anthropic Messages</option>
                  </select>
                </label>
                <label className="space-y-1">
                  <span className="block font-semibold text-[var(--ink-secondary)]">模型名称</span>
                  <input
                    type="text"
                    value={llmModel}
                    onChange={(e) => setLlmModel(e.target.value)}
                    placeholder="输入模型 ID"
                    className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs"
                  />
                </label>
              </div>

              <label className="block space-y-1">
                <span className="block font-semibold text-[var(--ink-secondary)]">接口地址 (Base URL)</span>
                <input
                  type="text"
                  value={llmBaseUrl}
                  onChange={(e) => setLlmBaseUrl(e.target.value)}
                  placeholder="输入兼容接口基础地址"
                  className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs"
                />
              </label>

              <div className="space-y-1">
                <div className="flex items-center justify-between">
                  <span className="font-semibold text-[var(--ink-secondary)]">独立访问凭证（留空复用已有）</span>
                  {assistantConfig?.has_dedicated_api_key && (
                    <label className="inline-flex items-center gap-1 text-[11px] text-[var(--ink-muted)]">
                      <input
                        type="checkbox"
                        checked={llmClearKey}
                        onChange={(e) => setLlmClearKey(e.target.checked)}
                      />
                      清空独立凭证
                    </label>
                  )}
                </div>
                <input
                  type="password"
                  value={llmApiKey}
                  onChange={(e) => setLlmApiKey(e.target.value)}
                  disabled={llmClearKey}
                  placeholder={assistantConfig?.api_key_masked ? `当前：${assistantConfig.api_key_masked}` : "本机模型可留空"}
                  className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs disabled:opacity-50"
                />
              </div>

              <label className="inline-flex items-center gap-2 text-[11px] text-[var(--ink-secondary)]">
                <input
                  type="checkbox"
                  checked={llmDisableThinking}
                  onChange={(e) => setLlmDisableThinking(e.target.checked)}
                />
                关闭深度思考 (disable_thinking)
              </label>
            </div>
          )}

          <div className="space-y-2 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-subtle)]/50 p-3">
            <div className="flex items-center justify-between">
              <span className="font-semibold text-[var(--ink-primary)]">视觉读图策略 (VLM)</span>
              <button
                type="button"
                onClick={() => {
                  setLlmModalOpen(false);
                  onOpenAgentConfig();
                }}
                className="text-[11px] font-medium text-[var(--accent)] hover:underline"
              >
                详细 VLM 参数
              </button>
            </div>
            <label className="flex items-center gap-2 text-[11px] text-[var(--ink-secondary)]">
              <input
                type="checkbox"
                checked={llmSupportsVision}
                onChange={(e) => setLlmSupportsVision(e.target.checked)}
              />
              当前问答主模型支持视觉 (supports_vision)
            </label>
            <select
              value={llmVlmMode}
              onChange={(e) => setLlmVlmMode(e.target.value)}
              className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs"
            >
              <option value="inherit_compiler">继承编译器 VLM 设置</option>
              <option value="reuse_main">复用问答主模型读图</option>
              <option value="custom">自定义独立问答 VLM（需在全局模型设置中填写端点）</option>
              <option value="disabled">禁用问答读图</option>
            </select>
          </div>

          {llmTestMsg && (
            <div
              className={`rounded-lg px-2.5 py-1.5 text-[11px] ${
                llmTestMsg.ok
                  ? "border border-emerald-200 bg-emerald-50 text-emerald-800 dark:border-emerald-800 dark:bg-emerald-950/35 dark:text-emerald-200"
                  : "border border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-800 dark:bg-rose-950/35 dark:text-rose-200"
              }`}
            >
              {llmTestMsg.text}
            </div>
          )}
        </div>

        <div className="flex items-center justify-between gap-2 border-t border-[var(--border-subtle)] px-4 py-3">
          <button
            type="button"
            disabled={llmTesting || (llmMode === "custom" && (!llmBaseUrl.trim() || !llmModel.trim()))}
            onClick={() => {
              void (async () => {
                setLlmTesting(true);
                setLlmTestMsg(null);
                try {
                  const payload: Record<string, unknown> = { probe_tools: true };
                  if (llmMode === "custom") {
                    payload.protocol = llmProtocol;
                    payload.base_url = llmBaseUrl.trim();
                    payload.model = llmModel.trim();
                    if (llmApiKey.trim()) payload.api_key = llmApiKey.trim();
                  }
                  const res = await api.testLlmConfig(payload);
                  const ts = res.tool_support;
                  const extra = ts
                    ? ts.supported
                      ? " · 原生工具调用可用"
                      : ` · 工具调用将降级 (${ts.reason || "unsupported"})`
                    : "";
                  setLlmTestMsg({
                    ok: Boolean(res.ok),
                    text: res.ok ? `连通成功 (${res.latency_ms || 0}ms)${extra}` : res.error || "连接测试失败",
                  });
                } catch (err) {
                  setLlmTestMsg({ ok: false, text: (err as Error).message });
                } finally {
                  setLlmTesting(false);
                }
              })();
            }}
            className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] disabled:opacity-50"
          >
            {llmTesting ? "测试中..." : "测试连接与工具调用"}
          </button>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => setLlmModalOpen(false)}
              className="rounded-lg px-3 py-1.5 text-xs font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
            >
              取消
            </button>
            <button
              type="button"
              disabled={llmSaving || (llmMode === "custom" && (!llmBaseUrl.trim() || !llmModel.trim()))}
              onClick={() => {
                void (async () => {
                  setLlmSaving(true);
                  try {
                    const ok = await updateAssistantLlm(
                      llmMode === "inherit"
                        ? {
                            mode: "inherit",
                            supports_vision: llmSupportsVision,
                            vlm_mode: llmVlmMode,
                          }
                        : {
                            mode: "custom",
                            protocol: llmProtocol,
                            base_url: llmBaseUrl.trim(),
                            model: llmModel.trim(),
                            ...(llmApiKey.trim() ? { api_key: llmApiKey.trim() } : {}),
                            ...(llmClearKey ? { clear_api_key: true } : {}),
                            disable_thinking: llmDisableThinking,
                            supports_vision: llmSupportsVision,
                            vlm_mode: llmVlmMode,
                          },
                    );
                    if (ok) setLlmModalOpen(false);
                  } finally {
                    setLlmSaving(false);
                  }
                })();
              }}
              className="rounded-lg bg-[var(--accent)] px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
            >
              {llmSaving ? "保存中..." : "保存配置"}
            </button>
          </div>
        </div>
      </dialog>

      {/* Native <dialog> Modal for Save Answer as Wiki Note or Layer-4 Memory */}
      <dialog
        ref={saveDlgRef}
        onCancel={(e) => {
          e.preventDefault();
          if (!saveSubmitting) setSaveTurn(null);
        }}
        onClick={(e) => {
          if (e.target === saveDlgRef.current && !saveSubmitting) setSaveTurn(null);
        }}
        className="m-auto w-[min(92vw,460px)] rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-0 text-[var(--ink-primary)] shadow-2xl backdrop:bg-black/40"
      >
        <div className="flex items-center justify-between border-b border-[var(--border-subtle)] px-4 py-3">
          <div className="flex items-center gap-2 text-sm font-bold">
            <BookmarkPlus className="h-4 w-4 text-[var(--accent)]" />
            <span>边问边记 · 一键沉淀</span>
          </div>
          <button
            type="button"
            disabled={saveSubmitting}
            onClick={() => setSaveTurn(null)}
            className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="space-y-3 p-4 text-xs">
          {localVaultItems.length === 0 ? (
            <div className="rounded-xl border border-amber-200 bg-amber-50/80 px-3 py-2.5 text-amber-900 dark:border-amber-800 dark:bg-amber-950/35 dark:text-amber-200">
              当前没有可写入的本地知识库（远端只读库不支持直接沉淀）。请先在「知识库」中接入至少一个本地文件夹。
            </div>
          ) : (
            <>
              <label className="block space-y-1">
                <span className="block font-semibold text-[var(--ink-secondary)]">目标本地知识库</span>
                <select
                  value={saveVaultId}
                  onChange={(e) => setSaveVaultId(e.target.value)}
                  className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs"
                >
                  {localVaultItems.map(({ id, info }) => (
                    <option key={id} value={id}>
                      {info.name || id}
                    </option>
                  ))}
                </select>
              </label>

              <div className="grid grid-cols-2 gap-2">
                <button
                  type="button"
                  onClick={() => setSaveMode("wiki_note")}
                  className={`rounded-xl border px-3 py-2 text-left transition-colors ${
                    saveMode === "wiki_note"
                      ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                      : "border-[var(--border-default)] bg-[var(--bg-subtle)] text-[var(--ink-secondary)]"
                  }`}
                >
                  <div className="font-bold">知识库笔记</div>
                  <div className="mt-0.5 text-[11px] opacity-80">写入知识库/笔记并立即可检</div>
                </button>
                <button
                  type="button"
                  onClick={() => setSaveMode("memory")}
                  className={`rounded-xl border px-3 py-2 text-left transition-colors ${
                    saveMode === "memory"
                      ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                      : "border-[var(--border-default)] bg-[var(--bg-subtle)] text-[var(--ink-secondary)]"
                  }`}
                >
                  <div className="font-bold">第 4 层记忆</div>
                  <div className="mt-0.5 text-[11px] opacity-80">沉淀为长期经验/决策/勘误</div>
                </button>
              </div>

              {saveMode === "memory" && (
                <label className="block space-y-1">
                  <span className="block font-semibold text-[var(--ink-secondary)]">记忆类型</span>
                  <select
                    value={saveMemoryKind}
                    onChange={(e) => setSaveMemoryKind(e.target.value)}
                    className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs"
                  >
                    <option value="insight">经验洞察 (insight)</option>
                    <option value="decision">决策结论 (decision)</option>
                    <option value="fact">事实记录 (fact)</option>
                    <option value="errata">勘误修正 (errata)</option>
                    <option value="preference">偏好规范 (preference)</option>
                  </select>
                </label>
              )}

              <label className="block space-y-1">
                <span className="block font-semibold text-[var(--ink-secondary)]">标题</span>
                <input
                  type="text"
                  value={saveTitle}
                  onChange={(e) => setSaveTitle(e.target.value)}
                  placeholder="输入沉淀笔记或记忆标题"
                  className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs"
                />
              </label>

              {saveTurn && saveTurn.citations.length > 0 && (
                <div className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-2.5 py-1.5 text-[11px] text-[var(--ink-muted)]">
                  将自动关联本轮引用的 {saveTurn.citations.length} 条参考出处（原件目录保持只读不被改动）。
                </div>
              )}
            </>
          )}
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-[var(--border-subtle)] px-4 py-3">
          <button
            type="button"
            disabled={saveSubmitting}
            onClick={() => setSaveTurn(null)}
            className="rounded-lg px-3 py-1.5 text-xs font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
          >
            取消
          </button>
          <button
            type="button"
            disabled={saveSubmitting || !saveVaultId || !saveTitle.trim() || !saveTurn?.answer}
            onClick={() => {
              if (!saveTurn) return;
              void (async () => {
                setSaveSubmitting(true);
                try {
                  const res = await api.saveAssistantNote({
                    vault_id: saveVaultId,
                    mode: saveMode,
                    title: saveTitle.trim(),
                    question: saveTurn.question,
                    answer: saveTurn.answer,
                    citations: saveTurn.citations,
                    memory_kind: saveMemoryKind,
                  });
                  if (res.mode === "wiki_note") {
                    onToast("success", `已沉淀为知识库笔记：${res.filename || res.path || res.title}`);
                  } else {
                    onToast("success", `已沉淀为第 4 层记忆（${res.note_id || "已保存"}）`);
                  }
                  setSaveTurn(null);
                } catch (err) {
                  onToast("error", `沉淀失败：${(err as Error).message}`);
                } finally {
                  setSaveSubmitting(false);
                }
              })();
            }}
            className="rounded-lg bg-[var(--accent)] px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
          >
            {saveSubmitting ? "沉淀中..." : "确认沉淀"}
          </button>
        </div>
      </dialog>
      <DingTalkConnectModal
        open={dingtalkModalOpen}
        onClose={() => setDingtalkModalOpen(false)}
        onAuthChanged={() => {
          refreshDingtalkStatus();
        }}
        onToast={onToast}
      />
    </div>
  );
};
