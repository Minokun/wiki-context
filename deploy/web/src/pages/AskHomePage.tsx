import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  BookOpen,
  Bot,
  Check,
  ChevronRight,
  Copy,
  Edit3,
  ExternalLink,
  Eye,
  FileSearch,
  Globe,
  History,
  Lock,
  PanelRightClose,
  PanelRightOpen,
  Plus,
  RefreshCw,
  Send,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Square,
  Trash2,
} from "lucide-react";
import { RemoteConfirmModal } from "../components/RemoteConfirmModal";
import { SafeMarkdownView } from "../components/SafeMarkdownView";
import { makeCitationKey, useAgentChat } from "../hooks/useAgentChat";
import { copyToClipboard, openCitationViewerWindow } from "../platform/adapter";
import type { AgentCitation, AgentTurn, WorkbenchJumpPayload } from "../types";
import {
  buildWorkbenchJumpPayload,
  formatCitationLocation,
  formatToolStepSummary,
  formatVaultRoutingTooltip,
  getRetrievalModeNotice,
  groupCitationsByVault,
  isVaultSensitivePool,
} from "../utils/assistantPoolRules";

interface AskHomePageProps {
  visible: boolean;
  refreshSignal: number;
  onOpenAgentConfig: () => void;
  onOpenVaultsPage: () => void;
  onJumpWorkbenchCitation: (payload: WorkbenchJumpPayload) => void;
  onToast: (kind: "success" | "error" | "info", msg: string) => void;
}

export const AskHomePage: React.FC<AskHomePageProps> = ({
  visible,
  refreshSignal,
  onOpenAgentConfig,
  onOpenVaultsPage,
  onJumpWorkbenchCitation,
  onToast,
}) => {
  const {
    assistantConfig,
    assistantSupported,
    assistantForbiddenReason,
    configLoading,
    historyList,
    activeConvId,
    isPersistedConv,
    isReadOnlyModelMismatch,
    turns,
    poolEntries,
    poolSelection,
    selectedVaultIds,
    isIncognito,
    streaming,
    streamingConvId,
    activeCitationKey,
    citationReads,
    setActiveCitationKey,
    refreshConfig,
    refreshHistory,
    toggleVault,
    startNewChat,
    openConversation,
    deleteConversation,
    enableVault,
    confirmRemoteVault,
    saveRemoteDescription,
    resetToolCache,
    sendQuestion,
    stopStreaming,
    readCitation,
  } = useAgentChat({ onToast });

  const [input, setInput] = useState("");
  const [rightOpen, setRightOpen] = useState(true);
  const [copiedTurnId, setCopiedTurnId] = useState("");
  const [togglingVid, setTogglingVid] = useState("");
  const [selectedTurnForCitations, setSelectedTurnForCitations] = useState("");
  const [modalState, setModalState] = useState<{
    open: boolean;
    mode: "confirm" | "description";
    vaultId: string;
    vaultName: string;
    initialDesc: string;
  }>({ open: false, mode: "confirm", vaultId: "", vaultName: "", initialDesc: "" });

  const isComposingRef = useRef(false);
  const messagesEndRef = useRef<HTMLDivElement | null>(null);
  const citationCardRefs = useRef<Record<string, HTMLDivElement | null>>({});

  useEffect(() => {
    if (refreshSignal > 0) {
      void refreshConfig();
      void refreshHistory();
    }
  }, [refreshSignal, refreshConfig, refreshHistory]);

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

  const authorizedVaultItems = useMemo(
    () => allVaultItems.filter((x) => Boolean(x.info.authorized)),
    [allVaultItems],
  );
  const setupNeededVaultItems = useMemo(
    () => allVaultItems.filter((x) => !x.info.authorized),
    [allVaultItems],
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

  const disabledPoolBanner = useMemo(() => {
    for (const v of poolEntries) {
      const st = poolSelection.perVault[v.id];
      if (v.authorized && st?.disabled && st.disabledReason) {
        return st.disabledReason;
      }
    }
    return "";
  }, [poolEntries, poolSelection.perVault]);

  const handleClickInlineCitation = (turnId: string, cit: AgentCitation) => {
    setSelectedTurnForCitations(turnId);
    setRightOpen(true);
    const key = makeCitationKey(cit);
    setActiveCitationKey(key);
    void readCitation(cit);
    setTimeout(() => {
      citationCardRefs.current[key]?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }, 60);
  };

  const handleSubmit = () => {
    const q = input.trim();
    if (!q || streaming || selectedVaultIds.length === 0 || isReadOnlyModelMismatch) return;
    setInput("");
    void sendQuestion(q);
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
            非本机回环绑定下已禁用内置问答
          </div>
          <p className="mt-1.5 leading-relaxed opacity-90">{assistantForbiddenReason}</p>
        </div>
      </div>
    );
  }

  const llmReady = Boolean(assistantConfig?.llm_ready);
  const activeModalVault = modalState.vaultId ? assistantConfig?.vaults?.[modalState.vaultId] : undefined;

  return (
    <div className="flex min-h-0 flex-1 overflow-hidden bg-[var(--bg-surface)]">
      {/* Left Rail: Conversation History (248px) */}
      <aside className="hidden w-[248px] shrink-0 flex-col border-r border-[var(--border-default)] bg-[var(--bg-sidebar)] md:flex">
        <div className="flex items-center justify-between gap-2 border-b border-[var(--border-subtle)] px-3 py-2.5">
          <div className="flex items-center gap-1.5 text-xs font-bold text-[var(--ink-primary)]">
            <History className="h-3.5 w-3.5 text-[var(--accent)]" />
            <span>对话历史</span>
          </div>
          <button
            type="button"
            onClick={() => startNewChat()}
            className="inline-flex items-center gap-1 rounded-lg bg-[var(--accent)] px-2.5 py-1 text-[11px] font-semibold text-white shadow-2xs hover:bg-[var(--accent-hover)]"
          >
            <Plus className="h-3 w-3" />
            新对话
          </button>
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

        <div className="flex-1 space-y-1 overflow-y-auto p-2.5">
          {historyList.length === 0 ? (
            <div className="rounded-xl border border-dashed border-[var(--border-default)] px-3 py-6 text-center text-[11px] text-[var(--ink-muted)]">
              暂无已保存的普通对话
            </div>
          ) : (
            historyList.map((conv) => {
              const isSelected = activeConvId === conv.id;
              const isLiveStreaming = streaming && streamingConvId === conv.id;
              const modelDiff =
                assistantConfig &&
                (conv.model_signature?.model !== assistantConfig.model ||
                  conv.model_signature?.base_url?.replace(/\/+$/, "") !==
                    assistantConfig.base_url?.replace(/\/+$/, ""));
              return (
                <div
                  key={conv.id}
                  className={`group flex items-start justify-between gap-1.5 rounded-xl border px-2.5 py-2 text-left transition-colors ${
                    isSelected
                      ? "border-[var(--accent)]/50 bg-[var(--accent-soft)]/50"
                      : "border-transparent hover:border-[var(--border-subtle)] hover:bg-[var(--bg-surface)]"
                  }`}
                >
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
                          只读
                        </span>
                      )}
                    </div>
                  </button>
                  <button
                    type="button"
                    title="删除对话"
                    aria-label={`删除对话 ${conv.title}`}
                    onClick={(e) => {
                      e.stopPropagation();
                      void deleteConversation(conv.id);
                    }}
                    className="mt-0.5 rounded p-1 text-[var(--ink-muted)] opacity-0 transition-opacity hover:bg-rose-500/10 hover:text-rose-600 group-hover:opacity-100 focus:opacity-100"
                  >
                    <Trash2 className="h-3 w-3" />
                  </button>
                </div>
              );
            })
          )}
        </div>
      </aside>

      {/* Center Stage: Chat Thread + Scope Bar + Composer */}
      <main className="flex min-w-0 flex-1 flex-col overflow-hidden">
        {/* Top Strip */}
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-subtle)] bg-[var(--bg-subtle)]/70 px-4 py-2">
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <span className="inline-flex items-center gap-1.5 font-bold text-[var(--ink-primary)]">
              <Bot className="h-4 w-4 text-[var(--accent)]" />
              跨库智能问答
            </span>
            {assistantConfig?.model ? (
              <button
                type="button"
                onClick={onOpenAgentConfig}
                className="inline-flex items-center gap-1 rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-0.5 font-mono text-[11px] text-[var(--ink-secondary)] hover:border-[var(--accent)]"
              >
                <span>{assistantConfig.model}</span>
                {assistantConfig.is_local_llm && (
                  <span className="rounded bg-emerald-500/15 px-1 text-[10px] font-sans font-semibold text-emerald-700 dark:text-emerald-300">
                    本机回环
                  </span>
                )}
              </button>
            ) : (
              <button
                type="button"
                onClick={onOpenAgentConfig}
                className="inline-flex items-center gap-1 rounded-md border border-amber-300 bg-amber-50 px-2 py-0.5 text-[11px] font-semibold text-amber-800 dark:border-amber-700 dark:bg-amber-950/50 dark:text-amber-200"
              >
                <Sparkles className="h-3 w-3" />
                点击配置大模型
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
              className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1 text-xs font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] md:hidden"
            >
              <Plus className="h-3.5 w-3.5" />
              新对话
            </button>
            <button
              type="button"
              onClick={() => setRightOpen((v) => !v)}
              title={rightOpen ? "收起出处面板" : "展开出处面板"}
              className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1 text-xs font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
            >
              {rightOpen ? <PanelRightClose className="h-3.5 w-3.5" /> : <PanelRightOpen className="h-3.5 w-3.5" />}
              <span>出处 ({activeCitationTurn?.citations.length || 0})</span>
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
                          {info.blocked_reason && (
                            <div className="mt-0.5 text-[11px] text-[var(--ink-muted)]">{info.blocked_reason}</div>
                          )}
                        </div>
                        {info.llm_egress === "forbid" ? (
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
                          className={`rounded-lg px-2.5 py-1.5 text-xs ${
                            turn.error_code === "replaced"
                              ? "border border-amber-200 bg-amber-50 text-amber-800 dark:border-amber-800 dark:bg-amber-950/35 dark:text-amber-200"
                              : "border border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-800 dark:bg-rose-950/35 dark:text-rose-200"
                          }`}
                        >
                          {turn.error}
                        </div>
                      )}

                      {/* Turn Footer Actions */}
                      {!turn.streaming && (turn.answer || (turn.citations.length > 0 && !suppress)) && (
                        <div className="flex items-center justify-between pt-1 text-[11px] text-[var(--ink-muted)]">
                          <div className="flex items-center gap-2">
                            {turn.citations.length > 0 && !suppress && (
                              <button
                                type="button"
                                onClick={() => {
                                  setSelectedTurnForCitations(turn.id);
                                  setRightOpen(true);
                                }}
                                className="font-medium text-[var(--accent)] hover:underline"
                              >
                                查看 {turn.citations.length} 条出处
                              </button>
                            )}
                          </div>
                          {turn.answer && (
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
                          )}
                        </div>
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
            {/* Authorized Vault Selection Pills */}
            {allVaultItems.length > 0 && (
              <div className="space-y-1.5">
                <div className="flex flex-wrap items-center gap-1.5">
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
                          <span className="text-[10px]" title={info.blocked_reason}>
                            受限
                          </span>
                        )}
                      </div>
                    );
                  })}
                </div>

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

            {isReadOnlyModelMismatch ? (
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50/80 px-3.5 py-2.5 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950/35 dark:text-amber-200">
                <span>当前大模型已与该历史对话不一致，原记录已锁定为只读，无法直接续问。</span>
                <button
                  type="button"
                  onClick={() => startNewChat()}
                  className="rounded-lg bg-[var(--accent)] px-3 py-1 font-semibold text-white hover:bg-[var(--accent-hover)]"
                >
                  新建对话
                </button>
              </div>
            ) : (
              <div className="flex items-end gap-2 rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-2 shadow-2xs focus-within:border-[var(--accent)]">
                <textarea
                  rows={2}
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  onCompositionStart={() => {
                    isComposingRef.current = true;
                  }}
                  onCompositionEnd={() => {
                    isComposingRef.current = false;
                  }}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && !e.shiftKey && !isComposingRef.current) {
                      e.preventDefault();
                      handleSubmit();
                    }
                  }}
                  disabled={!llmReady || selectedVaultIds.length === 0}
                  placeholder={
                    !llmReady
                      ? "请先配置大模型后再提问..."
                      : selectedVaultIds.length === 0
                        ? "请先在上方勾选或开启至少一个知识库..."
                        : "输入你的问题，按 Enter 发送、Shift+Enter 换行（模型将自动跨库查找与核验）..."
                  }
                  className="max-h-36 min-h-[44px] flex-1 resize-none bg-transparent px-2 py-1 text-[13px] text-[var(--ink-primary)] placeholder:text-[var(--ink-muted)] focus:outline-none disabled:cursor-not-allowed disabled:opacity-60"
                />
                {streaming ? (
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
                    disabled={!input.trim() || !llmReady || selectedVaultIds.length === 0}
                    onClick={handleSubmit}
                    className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded-xl bg-[var(--accent)] px-3.5 text-xs font-semibold text-white hover:bg-[var(--accent-hover)] disabled:cursor-not-allowed disabled:opacity-45"
                  >
                    <Send className="h-3.5 w-3.5" />
                    发送
                  </button>
                )}
              </div>
            )}
          </div>
        </div>
      </main>

      {/* Right Rail: Grouped Citations & Live Reader (320px) */}
      {rightOpen && (
        <aside className="hidden w-[320px] shrink-0 flex-col border-l border-[var(--border-default)] bg-[var(--bg-sidebar)] lg:flex">
          <div className="flex items-center justify-between border-b border-[var(--border-subtle)] px-3.5 py-2.5">
            <div className="flex items-center gap-1.5 text-xs font-bold text-[var(--ink-primary)]">
              <BookOpen className="h-3.5 w-3.5 text-[var(--accent)]" />
              <span>出处与原文核验</span>
            </div>
            <span className="rounded bg-[var(--bg-muted)] px-1.5 py-0.5 font-mono text-[11px] text-[var(--ink-secondary)]">
              {activeCitationTurn?.citations.length || 0} 条
            </span>
          </div>

          <div className="flex-1 space-y-4 overflow-y-auto p-3">
            {groupedCitations.length === 0 ? (
              <div className="rounded-xl border border-dashed border-[var(--border-default)] px-3 py-8 text-center text-[11px] text-[var(--ink-muted)]">
                提问并引用资料后，这里将按知识库分组列出全部出处并支持重读原文。
              </div>
            ) : (
              groupedCitations.map((group) => (
                <div key={group.vaultId} className="space-y-2">
                  <div className="flex items-center justify-between px-1 text-[11px] font-bold text-[var(--ink-secondary)]">
                    <span className="truncate">{group.vaultName}</span>
                    <span className="font-mono text-[var(--ink-muted)]">{group.citations.length}</span>
                  </div>
                  <div className="space-y-2">
                    {group.citations.map((cit) => {
                      const key = makeCitationKey(cit);
                      const isActive = activeCitationKey === key;
                      const loc = formatCitationLocation(cit);
                      const liveRead = citationReads[key];
                      const readRes = liveRead?.result;
                      return (
                        <div
                          key={`${key}-${cit.n}`}
                          ref={(el) => {
                            citationCardRefs.current[key] = el;
                          }}
                          className={`rounded-xl border p-2.5 text-xs transition-colors ${
                            isActive
                              ? "border-[var(--accent)] bg-[var(--bg-surface)] shadow-xs"
                              : "border-[var(--border-default)] bg-[var(--bg-surface)]"
                          }`}
                        >
                          <div className="flex items-start justify-between gap-2">
                            <div className="min-w-0 flex-1">
                              <div className="flex items-center gap-1.5">
                                <span className="rounded bg-[var(--accent-soft)] px-1.5 py-0.5 font-mono text-[10px] font-bold text-[var(--accent)]">
                                  [{cit.n}]
                                </span>
                                {loc && (
                                  <span className="font-mono text-[10px] text-[var(--ink-muted)]">{loc}</span>
                                )}
                              </div>
                              <div className="mt-1 truncate font-medium text-[var(--ink-primary)]" title={cit.source}>
                                {cit.source}
                              </div>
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

                          <div className="mt-2 flex items-center justify-between gap-2 border-t border-[var(--border-subtle)] pt-1.5 text-[11px]">
                            <button
                              type="button"
                              disabled={liveRead?.loading}
                              title="在新窗口中打开并渲染原文"
                              onClick={() => {
                                setActiveCitationKey(key);
                                void openCitationViewerWindow({
                                  vault_id: cit.vault_id,
                                  vault_name: cit.vault_name,
                                  source: cit.source,
                                  heading: cit.heading,
                                  line_start: cit.line_start,
                                  line_end: cit.line_end,
                                  page_num: cit.page_num,
                                  n: cit.n,
                                  errata: (cit.errata_pins || []).map((ep) => ep.text).filter(Boolean),
                                }).then((opened) => {
                                  if (!opened) {
                                    onToast("info", "浏览器拦截了弹窗，已改在当前卡片内展开原文");
                                    void readCitation(cit);
                                  }
                                });
                              }}
                              className="inline-flex items-center gap-1 font-medium text-[var(--ink-secondary)] hover:text-[var(--accent)] disabled:opacity-50"
                            >
                              <Eye className="h-3 w-3" />
                              <span>{liveRead?.loading ? "读取中..." : "重读原文"}</span>
                            </button>
                            <button
                              type="button"
                              onClick={() =>
                                onJumpWorkbenchCitation(
                                  buildWorkbenchJumpPayload(cit, activeCitationTurn?.question || ""),
                                )
                              }
                              className="inline-flex items-center gap-1 font-medium text-[var(--accent)] hover:underline"
                            >
                              <span>在检索测试中打开</span>
                              <ExternalLink className="h-3 w-3" />
                            </button>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </div>
              ))
            )}
          </div>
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
    </div>
  );
};
