import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, streamAgentAsk } from "../api/client";
import type {
  AgentCitation,
  AgentConversationSummary,
  AgentTurn,
  AssistantConfigResponse,
  CitationReadResponse,
} from "../types";
import {
  computeVaultSelectionState,
  pickDefaultSelectedVaults,
  type VaultPoolEntry,
} from "../utils/assistantPoolRules";

export function makeCitationKey(cit: Pick<AgentCitation, "vault_id" | "source" | "page_num" | "line_start" | "line_end">): string {
  return `${cit.vault_id}::${cit.source}::${cit.page_num ?? ""}::${cit.line_start ?? ""}::${cit.line_end ?? ""}`;
}

export function useAgentChat(options: {
  onToast: (kind: "success" | "error" | "info", msg: string) => void;
}) {
  const { onToast } = options;

  const [assistantConfig, setAssistantConfig] = useState<AssistantConfigResponse | null>(null);
  const [assistantSupported, setAssistantSupported] = useState(true);
  const [assistantForbiddenReason, setAssistantForbiddenReason] = useState("");
  const [configLoading, setConfigLoading] = useState(true);

  const [historyList, setHistoryList] = useState<AgentConversationSummary[]>([]);
  const [historyQuery, setHistoryQueryState] = useState("");
  const historyQueryRef = useRef("");
  const [activeConvId, setActiveConvId] = useState("");
  const [activeConvModelSig, setActiveConvModelSig] = useState<{ base_url: string; model: string } | null>(null);
  const [isPersistedConv, setIsPersistedConv] = useState(false);

  const [turns, setTurns] = useState<AgentTurn[]>([]);
  const [askMode, setAskMode] = useState<"fast" | "deep_research">("fast");
  const [selectedVaultIds, setSelectedVaultIds] = useState<string[]>([]);
  const [streaming, setStreaming] = useState(false);
  const [streamingConvId, setStreamingConvId] = useState("");

  const [activeCitationKey, setActiveCitationKey] = useState("");
  const [citationReads, setCitationReads] = useState<
    Record<string, { loading: boolean; result?: CitationReadResponse }>
  >({});

  const abortRef = useRef<AbortController | null>(null);
  const seqRef = useRef(0);
  const turnsRef = useRef<AgentTurn[]>(turns);
  turnsRef.current = turns;
  const activeConvIdRef = useRef(activeConvId);
  activeConvIdRef.current = activeConvId;
  const userTouchedSelectionRef = useRef(false);

  const poolEntries = useMemo<VaultPoolEntry[]>(() => {
    const vmap = assistantConfig?.vaults || {};
    return Object.entries(vmap).map(([id, info]) => ({
      id,
      name: String(info.name || id),
      kind: info.kind === "remote" ? "remote" : "local",
      sensitive: Boolean(info.sensitive),
      llm_egress: (info.llm_egress || (info.sensitive ? "only_local" : "allow")) as VaultPoolEntry["llm_egress"],
      authorized: Boolean(info.authorized),
    }));
  }, [assistantConfig]);

  const poolSelection = useMemo(
    () =>
      computeVaultSelectionState(poolEntries, selectedVaultIds, {
        isPersistedConversation: isPersistedConv,
      }),
    [poolEntries, selectedVaultIds, isPersistedConv],
  );

  const isModelSwitchedHint = useMemo(() => {
    if (!isPersistedConv || !activeConvModelSig || !assistantConfig) return false;
    const curBase = String(assistantConfig.base_url || "").trim().replace(/\/+$/, "");
    const curModel = String(assistantConfig.model || "").trim();
    const savedBase = String(activeConvModelSig.base_url || "").trim().replace(/\/+$/, "");
    const savedModel = String(activeConvModelSig.model || "").trim();
    if (!savedBase && !savedModel) return false;
    return savedBase !== curBase || savedModel !== curModel;
  }, [isPersistedConv, activeConvModelSig, assistantConfig]);

  // Policy A: non-sensitive persisted conversations can continue seamlessly after switching models.
  const isReadOnlyModelMismatch = false;

  const refreshHistory = useCallback(async (qOverride?: string) => {
    try {
      const q = qOverride !== undefined ? qOverride : historyQueryRef.current;
      const res = await api.listAssistantHistory(200, q);
      setHistoryList(res.conversations || []);
    } catch {
      // ignore if disabled or forbidden
    }
  }, []);

  const setHistoryQuery = useCallback(
    (q: string) => {
      historyQueryRef.current = q;
      setHistoryQueryState(q);
      void refreshHistory(q);
    },
    [refreshHistory],
  );

  const refreshConfig = useCallback(async () => {
    setConfigLoading(true);
    try {
      const res = await api.getAssistantConfig();
      setAssistantSupported(res.supported);
      if (res.forbidden) {
        setAssistantForbiddenReason(res.error || "内置问答当前不可用");
        setAssistantConfig(null);
      } else {
        setAssistantForbiddenReason("");
        setAssistantConfig(res.config);
        if (res.config) {
          const entries: VaultPoolEntry[] = Object.entries(res.config.vaults || {}).map(([id, info]) => ({
            id,
            name: String(info.name || id),
            kind: info.kind === "remote" ? "remote" : "local",
            sensitive: Boolean(info.sensitive),
            llm_egress: (info.llm_egress || (info.sensitive ? "only_local" : "allow")) as VaultPoolEntry["llm_egress"],
            authorized: Boolean(info.authorized),
          }));
          setSelectedVaultIds((prev) => {
            if (!userTouchedSelectionRef.current && prev.length === 0) {
              return pickDefaultSelectedVaults(entries);
            }
            const nextState = computeVaultSelectionState(entries, prev, {
              isPersistedConversation: isPersistedConv,
            });
            if (nextState.validSelectedIds.length === 0 && !userTouchedSelectionRef.current) {
              return pickDefaultSelectedVaults(entries);
            }
            return nextState.validSelectedIds;
          });
        }
      }
    } catch {
      // non-fatal during transient refresh
    } finally {
      setConfigLoading(false);
    }
  }, [isPersistedConv]);

  useEffect(() => {
    void refreshConfig();
    void refreshHistory();
  }, [refreshConfig, refreshHistory]);

  useEffect(() => {
    return () => {
      seqRef.current += 1;
      abortRef.current?.abort();
      abortRef.current = null;
    };
  }, []);

  const toggleVault = useCallback(
    (vid: string) => {
      userTouchedSelectionRef.current = true;
      setSelectedVaultIds((prev) => {
        if (prev.includes(vid)) {
          return prev.filter((id) => id !== vid);
        }
        const status = poolSelection.perVault[vid];
        if (status?.disabled) return prev;
        return [...prev, vid];
      });
    },
    [poolSelection.perVault],
  );

  const startNewChat = useCallback(
    (forceSelectIds?: string[]) => {
      seqRef.current += 1;
      abortRef.current?.abort();
      abortRef.current = null;
      setStreaming(false);
      setStreamingConvId("");
      setActiveConvId("");
      setActiveConvModelSig(null);
      setIsPersistedConv(false);
      setTurns([]);
      setActiveCitationKey("");
      setCitationReads({});
      userTouchedSelectionRef.current = Boolean(forceSelectIds);
      if (forceSelectIds) {
        setSelectedVaultIds(forceSelectIds);
      } else {
        setSelectedVaultIds(pickDefaultSelectedVaults(poolEntries));
      }
    },
    [poolEntries],
  );

  const openConversation = useCallback(
    async (convId: string) => {
      try {
        const detail = await api.getAssistantHistory(convId);
        // Stop client view subscription sequence only if opening a distinct chat cleanly
        seqRef.current += 1;
        abortRef.current?.abort();
        abortRef.current = null;
        setStreaming(false);
        setStreamingConvId("");
        setActiveConvId(detail.id);
        setActiveConvModelSig(detail.model_signature || null);
        setIsPersistedConv(true);
        setActiveCitationKey("");
        setCitationReads({});
        userTouchedSelectionRef.current = true;

        const mappedTurns: AgentTurn[] = (detail.turns || []).map((t) => ({
          id: t.turn_id,
          turn_id: t.turn_id,
          question: t.question,
          answer: t.answer || "",
          citations: (t.citations || []) as AgentCitation[],
          toolSteps: (t.tool_trace || []).map((s) => ({ ...s, status: s.status || "done" })),
          retrieval_mode: t.retrieval_mode || "",
          streaming: false,
          thinking: false,
          error: t.error || undefined,
          meta: t.elapsed_ms
            ? {
                elapsed_ms: t.elapsed_ms,
                channel: "history",
                chars: (t.answer || "").length,
                retrieval_mode: t.retrieval_mode,
              }
            : undefined,
        }));
        setTurns(mappedTurns);

        const authorizedIds = new Set(poolEntries.filter((v) => v.authorized).map((v) => v.id));
        const restored = (detail.vault_ids || []).filter((id) => authorizedIds.has(id));
        const safeState = computeVaultSelectionState(
          poolEntries,
          restored.length > 0 ? restored : pickDefaultSelectedVaults(poolEntries),
          { isPersistedConversation: true },
        );
        setSelectedVaultIds(safeState.validSelectedIds);
      } catch (e) {
        onToast("error", e instanceof Error ? e.message : String(e));
      }
    },
    [poolEntries, onToast],
  );

  const renameConversation = useCallback(
    async (convId: string, title: string): Promise<boolean> => {
      const clean = title.trim();
      if (!clean) {
        onToast("error", "对话标题不能为空");
        return false;
      }
      try {
        const res = await api.renameAssistantHistory(convId, clean);
        const updated = res.conversation;
        setHistoryList((prev) =>
          prev.map((c) => (c.id === convId ? { ...c, title: updated?.title || clean } : c)),
        );
        onToast("success", "已更新对话标题");
        return true;
      } catch (e) {
        onToast("error", e instanceof Error ? e.message : String(e));
        return false;
      }
    },
    [onToast],
  );

  const updateAssistantLlm = useCallback(
    async (payload: Parameters<typeof api.updateAssistantLlm>[0]): Promise<boolean> => {
      try {
        const cfg = await api.updateAssistantLlm(payload);
        setAssistantConfig(cfg);
        onToast("success", payload.mode === "custom" ? "已保存问答专用模型" : "已切换为继承编译模型");
        return true;
      } catch (e) {
        onToast("error", e instanceof Error ? e.message : String(e));
        return false;
      }
    },
    [onToast],
  );

  const selectVaultIdsDirectly = useCallback((nextIds: string[]) => {
    userTouchedSelectionRef.current = true;
    setSelectedVaultIds(nextIds);
  }, []);

  const deleteConversation = useCallback(
    async (convId: string) => {
      try {
        await api.deleteAssistantHistory(convId);
        setHistoryList((prev) => prev.filter((c) => c.id !== convId));
        if (activeConvIdRef.current === convId) {
          startNewChat();
        }
        onToast("info", "已删除对话记录");
      } catch (e) {
        onToast("error", e instanceof Error ? e.message : String(e));
      }
    },
    [onToast, startNewChat],
  );

  const enableVault = useCallback(
    async (vaultId: string, enabled: boolean) => {
      try {
        const cfg = await api.setAssistantVault(vaultId, enabled);
        setAssistantConfig(cfg);
        if (enabled) {
          setSelectedVaultIds((prev) => {
            if (prev.includes(vaultId)) return prev;
            const entries: VaultPoolEntry[] = Object.entries(cfg.vaults || {}).map(([id, info]) => ({
              id,
              name: String(info.name || id),
              kind: info.kind === "remote" ? "remote" : "local",
              sensitive: Boolean(info.sensitive),
              llm_egress: (info.llm_egress || (info.sensitive ? "only_local" : "allow")) as VaultPoolEntry["llm_egress"],
              authorized: Boolean(info.authorized),
            }));
            const nextState = computeVaultSelectionState(entries, [...prev, vaultId], {
              isPersistedConversation: isPersistedConv,
            });
            return nextState.validSelectedIds;
          });
        }
        onToast("success", enabled ? "已开启知识库问答权限" : "已关闭该库问答权限");
      } catch (e) {
        onToast("error", e instanceof Error ? e.message : String(e));
        throw e;
      }
    },
    [isPersistedConv, onToast],
  );

  const confirmRemoteVault = useCallback(
    async (vaultId: string) => {
      try {
        const cfg = await api.confirmRemoteVault(vaultId, true, true);
        setAssistantConfig(cfg);
        setSelectedVaultIds((prev) => {
          if (prev.includes(vaultId)) return prev;
          const entries: VaultPoolEntry[] = Object.entries(cfg.vaults || {}).map(([id, info]) => ({
            id,
            name: String(info.name || id),
            kind: info.kind === "remote" ? "remote" : "local",
            sensitive: Boolean(info.sensitive),
            llm_egress: (info.llm_egress || (info.sensitive ? "only_local" : "allow")) as VaultPoolEntry["llm_egress"],
            authorized: Boolean(info.authorized),
          }));
          return computeVaultSelectionState(entries, [...prev, vaultId], {
            isPersistedConversation: isPersistedConv,
          }).validSelectedIds;
        });
        onToast("success", "已确认外发策略并启用远端知识库");
      } catch (e) {
        onToast("error", e instanceof Error ? e.message : String(e));
        throw e;
      }
    },
    [isPersistedConv, onToast],
  );

  const saveRemoteDescription = useCallback(
    async (vaultId: string, description: string) => {
      try {
        await api.saveRemoteDescription(vaultId, description);
        await refreshConfig();
        onToast("success", "已保存远端库描述");
      } catch (e) {
        onToast("error", e instanceof Error ? e.message : String(e));
        throw e;
      }
    },
    [onToast, refreshConfig],
  );

  const resetToolCache = useCallback(async () => {
    try {
      await api.resetAssistantToolCache();
      await refreshConfig();
      onToast("info", "已清除工具支持降级缓存，下次提问将重新探测");
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  }, [onToast, refreshConfig]);

  const stopStreaming = useCallback(() => {
    seqRef.current += 1;
    abortRef.current?.abort();
    abortRef.current = null;
    setStreaming(false);
    setStreamingConvId("");
    setTurns((prev) => prev.map((t) => (t.streaming ? { ...t, streaming: false, thinking: false } : t)));
  }, []);

  const readCitation = useCallback(async (cit: AgentCitation) => {
    const key = makeCitationKey(cit);
    setActiveCitationKey(key);
    setCitationReads((prev) => ({
      ...prev,
      [key]: { loading: true, result: prev[key]?.result },
    }));
    const res = await api.readAssistantCitation({
      vault_id: cit.vault_id,
      source: cit.source,
      start_line: cit.line_start ?? null,
      end_line: cit.line_end ?? null,
      page_num: cit.page_num ?? null,
      mode: "lines",
    });
    setCitationReads((prev) => ({
      ...prev,
      [key]: { loading: false, result: res },
    }));
  }, []);

  const sendQuestion = useCallback(
    async (rawQuestion: string, modeOverride?: "fast" | "deep_research") => {
      const q = rawQuestion.trim();
      const vids = poolSelection.validSelectedIds;
      const effMode = modeOverride || askMode;
      if (!q || vids.length === 0) return;
      if (isReadOnlyModelMismatch) {
        onToast("error", "当前模型与历史对话不一致，请新建对话或切回原模型");
        return;
      }

      seqRef.current += 1;
      const mySeq = seqRef.current;
      abortRef.current?.abort();
      const ctrl = new AbortController();
      abortRef.current = ctrl;

      const baseTurns = turnsRef.current;
      const historyPayload = baseTurns
        .filter(
          (t) =>
            t.question.trim().length > 0 &&
            ((!t.error && t.answer.trim().length > 0) ||
              Boolean(t.error) ||
              t.citations.length > 0),
        )
        .slice(-3)
        .map((t) => ({
          q: t.question,
          a: t.answer.slice(0, 600),
          status: t.error ? "error" : "done",
          ...(t.error ? { error: t.error.slice(0, 200) } : {}),
          citations: t.citations,
        }));

      const localTurnId = `${Date.now()}-${mySeq}`;
      const newTurn: AgentTurn = {
        id: localTurnId,
        mode: effMode,
        question: q,
        answer: "",
        citations: [],
        toolSteps: [],
        streaming: true,
        thinking: false,
      };

      setTurns([...baseTurns, newTurn]);
      setStreaming(true);
      setStreamingConvId(activeConvIdRef.current);

      let receivedDoneOrError = false;
      let resolvedConvId = activeConvIdRef.current;

      try {
        await streamAgentAsk(
          {
            vault_ids: vids,
            question: q,
            mode: effMode,
            ...(activeConvIdRef.current ? { conv_id: activeConvIdRef.current } : {}),
            ...(poolSelection.isIncognito || !activeConvIdRef.current ? { history: historyPayload } : {}),
          },
          {
            onMeta: (meta) => {
              if (seqRef.current !== mySeq) return;
              if (meta.conv_id && !meta.incognito) {
                resolvedConvId = meta.conv_id;
                setActiveConvId(meta.conv_id);
                setStreamingConvId(meta.conv_id);
                setIsPersistedConv(true);
                if (assistantConfig) {
                  setActiveConvModelSig({
                    base_url: assistantConfig.base_url,
                    model: assistantConfig.model,
                  });
                }
              }
              setTurns((prev) =>
                prev.map((t) =>
                  t.id === localTurnId
                    ? {
                        ...t,
                        turn_id: meta.turn_id || t.turn_id,
                        excluded_vaults: meta.excluded_vaults || [],
                      }
                    : t,
                ),
              );
            },
            onTool: (step) => {
              if (seqRef.current !== mySeq) return;
              setTurns((prev) =>
                prev.map((t) => {
                  if (t.id !== localTurnId) return t;
                  const nextSteps = [...t.toolSteps];
                  if (step.id) {
                    const idx = nextSteps.findIndex((x) => x.id === step.id);
                    if (idx >= 0) {
                      nextSteps[idx] = step;
                      return { ...t, toolSteps: nextSteps };
                    }
                  }
                  nextSteps.push(step);
                  return { ...t, toolSteps: nextSteps };
                }),
              );
            },
            onEvidence: (resp) => {
              if (seqRef.current !== mySeq) return;
              const cites = (resp.citations || []) as AgentCitation[];
              setTurns((prev) =>
                prev.map((t) => (t.id === localTurnId ? { ...t, citations: cites } : t)),
              );
            },
            onThinking: (val) => {
              if (seqRef.current !== mySeq) return;
              setTurns((prev) =>
                prev.map((t) => (t.id === localTurnId ? { ...t, thinking: val } : t)),
              );
            },
            onDelta: (chunk) => {
              if (seqRef.current !== mySeq) return;
              setTurns((prev) =>
                prev.map((t) =>
                  t.id === localTurnId ? { ...t, thinking: false, answer: t.answer + chunk } : t,
                ),
              );
            },
            onResetDelta: () => {
              if (seqRef.current !== mySeq) return;
              setTurns((prev) =>
                prev.map((t) => (t.id === localTurnId ? { ...t, answer: "" } : t)),
              );
            },
            onDone: (meta) => {
              if (seqRef.current !== mySeq) return;
              receivedDoneOrError = true;
              setTurns((prev) =>
                prev.map((t) =>
                  t.id === localTurnId
                    ? {
                        ...t,
                        streaming: false,
                        thinking: false,
                        retrieval_mode: meta.retrieval_mode,
                        degraded_reason: meta.degraded_reason,
                        meta,
                      }
                    : t,
                ),
              );
            },
            onError: (errObj) => {
              if (seqRef.current !== mySeq) return;
              receivedDoneOrError = true;
              const msg =
                errObj.code === "replaced" ? "已被新的问答请求中断" : errObj.error || "生成失败";
              setTurns((prev) =>
                prev.map((t) =>
                  t.id === localTurnId
                    ? { ...t, streaming: false, thinking: false, error: msg, error_code: errObj.code }
                    : t,
                ),
              );
            },
          },
          ctrl.signal,
        );
      } catch (err) {
        if (seqRef.current !== mySeq) {
          // Locally superseded by a newer request / new chat
          setTurns((prev) =>
            prev.map((t) =>
              t.id === localTurnId && t.streaming
                ? { ...t, streaming: false, thinking: false, error: "已被新的问答请求中断", error_code: "replaced" }
                : t,
            ),
          );
          return;
        }
        const isAbort =
          ctrl.signal.aborted || (err instanceof DOMException && err.name === "AbortError");
        if (!isAbort && !receivedDoneOrError) {
          const msg = err instanceof Error ? err.message : String(err);
          setTurns((prev) =>
            prev.map((t) =>
              t.id === localTurnId ? { ...t, streaming: false, thinking: false, error: msg } : t,
            ),
          );
          onToast("error", msg);
        }
      } finally {
        if (seqRef.current === mySeq) {
          setStreaming(false);
          setStreamingConvId("");
          setTurns((prev) =>
            prev.map((t) =>
              t.id === localTurnId && t.streaming ? { ...t, streaming: false, thinking: false } : t,
            ),
          );
          if (resolvedConvId) {
            void refreshHistory();
          }
          void refreshConfig();
        }
      }
    },
    [
      askMode,
      assistantConfig,
      isReadOnlyModelMismatch,
      onToast,
      poolSelection.isIncognito,
      poolSelection.validSelectedIds,
      refreshConfig,
      refreshHistory,
    ],
  );

  return {
    assistantConfig,
    assistantSupported,
    assistantForbiddenReason,
    configLoading,
    historyList,
    historyQuery,
    setHistoryQuery,
    activeConvId,
    activeConvModelSig,
    isPersistedConv,
    isReadOnlyModelMismatch,
    isModelSwitchedHint,
    turns,
    askMode,
    setAskMode,
    poolEntries,
    poolSelection,
    selectedVaultIds: poolSelection.validSelectedIds,
    isIncognito: poolSelection.isIncognito,
    streaming,
    streamingConvId,
    activeCitationKey,
    citationReads,
    setActiveCitationKey,
    refreshConfig,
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
    retryTurn: useCallback(
      (turnId: string) => {
        const target = turnsRef.current.find((t) => t.id === turnId);
        if (!target || !target.question.trim()) return;
        const origMode =
          target.mode === "deep_research" || target.retrieval_mode === "deep_research"
            ? "deep_research"
            : target.mode;
        void sendQuestion(target.question, origMode);
      },
      [sendQuestion],
    ),
    stopStreaming,
    readCitation,
  };
}
