import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  Archive,
  Calendar,
  Check,
  ChevronDown,
  ChevronRight,
  Edit3,
  Eye,
  FolderArchive,
  History,
  Plus,
  RefreshCw,
  Sparkles,
  Trash2,
  Upload,
  UserCheck,
  X,
} from "lucide-react";
import { api } from "../api/client";
import { MemoryPortraitPanel } from "../components/MemoryPortraitPanel";
import {
  formatOccurredRange,
  formatProofBadge,
  toDateInputValue,
} from "../utils/memoryHelpers";
import { formatShanghaiDateTime } from "../utils/time";
import type {
  ClientInfo,
  LlmCompilerStatus,
  MemoryConflictRecord,
  MemoryDreamReport,
  MemoryItem,
  MemoryLintReport,
  MemoryPortraitInfo,
  MemoryProjectInfo,
  VaultInfo,
} from "../types";

interface MemoryPageProps {
  vaults: VaultInfo[];
  clients: ClientInfo[];
  llmCompiler: LlmCompilerStatus | null;
  memoryMcpEnabled?: boolean;
  onOpenAgentConfig: () => void;
  onRefresh: () => void;
  onToast: (kind: "success" | "error" | "info", msg: string) => void;
}

const KIND_LABELS: Record<string, string> = {
  preference: "偏好习惯",
  rule: "硬性规则",
  profile: "个人画像",
  fact: "项目事实",
  procedure: "实操流程",
  reference: "参考入口",
  episode: "阶段记录",
  errata: "原件纠错",
  decision: "结论决策",
  insight: "经验备忘",
  glossary: "名词解释",
};

const STATUS_LABELS: Record<string, string> = {
  active: "生效中",
  superseded: "已被替代",
  consolidated: "已沉淀",
  archived: "已归档",
};

type MemorySortOption = "updated_desc" | "updated_asc" | "created_desc" | "created_asc" | "default";

const splitCsv = (raw: string): string[] =>
  raw
    .split(/[,，]/)
    .map((s) => s.trim())
    .filter(Boolean);

const formatProjectReason = (reason: string): string => {
  if (!reason) return "";
  if (reason === "paths_missing") return "本地目录已删除";
  if (reason.startsWith("inactive>")) return `超 ${reason.slice(9).replace(/d$/, "")} 天未活跃`;
  if (reason === "manual_archive") return "手动封存";
  if (reason === "manual_dormant") return "手动休眠";
  if (reason === "reactivated_on_activity" || reason === "reactivated_on_write") return "近期活跃恢复";
  return reason;
};

const formatConflictReason = (rec: MemoryConflictRecord): { label: string; isGuard: boolean } => {
  if (rec.blocked_reason === "pinned_core_guard") {
    return { label: "置顶核心规则保护（未自动覆盖）", isGuard: true };
  }
  if (rec.blocked_reason === "trust_tier_guard") {
    return { label: "高信任等级保护（未自动覆盖）", isGuard: true };
  }
  if (rec.blocked_reason === "ambiguous_multiple_candidates") {
    return { label: "命中多条相似旧记忆（需人工确认）", isGuard: true };
  }
  if (rec.reason === "explicit_update_signal") {
    return { label: "检测到替换 / 迁移描述", isGuard: false };
  }
  if (rec.reason.startsWith("slot_value_changed:")) {
    return { label: "关键参数值变更", isGuard: false };
  }
  if (rec.reason === "rule_polarity_reversed") {
    return { label: "规则方向反转", isGuard: false };
  }
  return { label: "同主题内容相似", isGuard: false };
};

export const MemoryPage: React.FC<MemoryPageProps> = ({
  vaults,
  clients,
  llmCompiler,
  memoryMcpEnabled = false,
  onOpenAgentConfig,
  onRefresh,
  onToast,
}) => {
  const localVaults = useMemo(() => vaults.filter((v) => v.kind === "local"), [vaults]);
  const [targetId, setTargetId] = useState<string>("__global__");
  const isGlobal = targetId === "__global__";

  const [items, setItems] = useState<MemoryItem[]>([]);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [statusFilter, setStatusFilter] = useState("active");
  const [scopeFilter, setScopeFilter] = useState("all");
  const [kindFilter, setKindFilter] = useState("all");
  const [sortBy, setSortBy] = useState<MemorySortOption>("updated_desc");
  const [queryText, setQueryText] = useState("");
  const [asOf, setAsOf] = useState("");
  const [timeFrom, setTimeFrom] = useState("");
  const [timeTo, setTimeTo] = useState("");
  const [loading, setLoading] = useState(false);

  const [mcpEnabled, setMcpEnabled] = useState(memoryMcpEnabled);
  const [memoryRoot, setMemoryRoot] = useState("");
  const [coreMd, setCoreMd] = useState("");
  const [showCore, setShowCore] = useState(false);
  const [portrait, setPortrait] = useState<MemoryPortraitInfo | null>(null);
  const [showPortrait, setShowPortrait] = useState(false);
  const [expandedEvolutionIds, setExpandedEvolutionIds] = useState<Record<string, boolean>>({});

  const [editingId, setEditingId] = useState<string | null>(null);
  const [formKind, setFormKind] = useState("auto");
  const [formScope, setFormScope] = useState<"global" | "project" | "agent">("global");
  const [formProject, setFormProject] = useState("");
  const [formText, setFormText] = useState("");
  const [formTriggers, setFormTriggers] = useState("");
  const [formWhy, setFormWhy] = useState("");
  const [formTags, setFormTags] = useState("");
  const [formSources, setFormSources] = useState("");
  const [formOccurredStart, setFormOccurredStart] = useState("");
  const [formOccurredEnd, setFormOccurredEnd] = useState("");
  const [origOccurredStartDate, setOrigOccurredStartDate] = useState("");
  const [origOccurredEndDate, setOrigOccurredEndDate] = useState("");
  const [formPinned, setFormPinned] = useState(false);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [aiFilledText, setAiFilledText] = useState("");
  const [enrichingIds, setEnrichingIds] = useState<string[]>([]);

  const [lintReport, setLintReport] = useState<MemoryLintReport | null>(null);
  const [dreamReport, setDreamReport] = useState<MemoryDreamReport | null>(null);
  const [busy, setBusy] = useState<"" | "save" | "autofill" | "lint" | "dream" | "sync" | "import">("");

  const [showImport, setShowImport] = useState(false);
  const [importText, setImportText] = useState("");

  const [projects, setProjects] = useState<MemoryProjectInfo[]>([]);
  const [conflicts, setConflicts] = useState<MemoryConflictRecord[]>([]);
  const [showProjects, setShowProjects] = useState(false);
  const [showConflicts, setShowConflicts] = useState(false);
  const [projectBusyKey, setProjectBusyKey] = useState("");
  const [conflictBusyId, setConflictBusyId] = useState("");

  useEffect(() => {
    setMcpEnabled(memoryMcpEnabled);
  }, [memoryMcpEnabled]);

  const mountedClientCount = useMemo(
    () => clients.filter((c) => c.memory_configured).length,
    [clients],
  );

  const projectStatusMap = useMemo(() => {
    const m: Record<string, MemoryProjectInfo> = {};
    for (const p of projects) {
      m[p.project] = p;
    }
    return m;
  }, [projects]);

  const inactiveProjectCount = useMemo(
    () => projects.filter((p) => p.status === "dormant" || p.status === "archived").length,
    [projects],
  );

  const loadMemories = useCallback(async () => {
    setLoading(true);
    try {
      const [res, coreRes, cflRes, projRes, portraitRes] = await Promise.all([
        api.listMemory(
          targetId,
          statusFilter,
          kindFilter,
          queryText,
          isGlobal ? scopeFilter : "all",
          sortBy,
          {
            as_of: asOf || undefined,
            time_from: timeFrom || undefined,
            time_to: timeTo || undefined,
          },
        ),
        api.getMemoryCore().catch(() => null),
        api.listMemoryConflicts(targetId, "open").catch(() => null),
        isGlobal ? api.listMemoryProjects().catch(() => null) : Promise.resolve(null),
        isGlobal ? api.getMemoryPortrait().catch(() => null) : Promise.resolve(null),
      ]);
      setItems(Array.isArray(res.items) ? res.items : Array.isArray(res.notes) ? res.notes : []);
      setCounts(res.counts || {});
      if (coreRes) {
        setCoreMd(coreRes.core_markdown || "");
        setMemoryRoot(coreRes.memory_root || "");
        setMcpEnabled(Boolean(coreRes.memory_mcp_enabled));
      }
      if (cflRes && Array.isArray(cflRes.conflicts)) {
        setConflicts(cflRes.conflicts);
      } else {
        setConflicts([]);
      }
      if (isGlobal && projRes && Array.isArray(projRes.projects)) {
        setProjects(projRes.projects);
      } else if (!isGlobal) {
        setProjects([]);
      }
      if (isGlobal) {
        setPortrait(portraitRes);
      } else {
        setPortrait(null);
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }, [
    targetId,
    statusFilter,
    kindFilter,
    queryText,
    isGlobal,
    scopeFilter,
    sortBy,
    asOf,
    timeFrom,
    timeTo,
    onToast,
  ]);

  useEffect(() => {
    void loadMemories();
  }, [targetId, statusFilter, kindFilter, scopeFilter, sortBy, asOf, timeFrom, timeTo]);

  const resetForm = () => {
    setEditingId(null);
    setFormKind("auto");
    setFormScope("global");
    setFormProject("");
    setFormText("");
    setFormTriggers("");
    setFormWhy("");
    setFormTags("");
    setFormSources("");
    setFormOccurredStart("");
    setFormOccurredEnd("");
    setOrigOccurredStartDate("");
    setOrigOccurredEndDate("");
    setFormPinned(false);
    setShowAdvanced(false);
    setAiFilledText("");
  };

  const startEdit = (m: MemoryItem) => {
    setEditingId(m.note_id);
    setFormKind(m.kind || "fact");
    if (m.scope === "project" || m.scope === "agent" || m.scope === "global") {
      setFormScope(m.scope);
    }
    setFormProject(m.project || "");
    setFormText(m.text || "");
    setFormTriggers((m.triggers || []).join(", "));
    setFormWhy(m.why || "");
    setFormTags((m.tags || []).join(", "));
    setFormSources((m.related_sources || []).join(", "));
    const occStart = toDateInputValue(m.occurred_start);
    const occEnd = toDateInputValue(m.occurred_end);
    setFormOccurredStart(occStart);
    setFormOccurredEnd(occEnd);
    setOrigOccurredStartDate(occStart);
    setOrigOccurredEndDate(occEnd);
    setFormPinned(Boolean(m.pinned));
    setShowAdvanced(true);
    setAiFilledText("");
  };

  const handleAutofill = async () => {
    const raw = formText.trim();
    if (!raw) return;
    if (!llmCompiler?.ready) {
      onOpenAgentConfig();
      onToast("info", "请先配置整理大模型 API Key");
      return;
    }
    setBusy("autofill");
    try {
      const res = await api.autofillMemory({
        vault_id: targetId,
        text: raw,
        ...(isGlobal ? { scope: formScope, project: formProject.trim() || undefined } : {}),
        existing_kind: formKind !== "auto" ? formKind : undefined,
      });
      setFormKind(res.kind);
      setFormTriggers((res.triggers || []).join(", "));
      setFormWhy(res.why || "");
      setFormTags((res.tags || []).join(", "));
      if (isGlobal) {
        setFormPinned(Boolean(res.pinned));
      }
      setAiFilledText(raw);
      setShowAdvanced(true);
      onToast(
        "success",
        `AI 已判断为「${KIND_LABELS[res.kind] || res.kind}」，生成 ${(res.triggers || []).length} 个触发词，可直接保存或微调`,
      );
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  const handleSubmit = async () => {
    const rawText = formText.trim();
    if (!rawText) return;
    if (formOccurredStart && formOccurredEnd && formOccurredStart > formOccurredEnd) {
      onToast("error", "事件开始日期不能晚于结束日期");
      return;
    }
    setBusy("save");
    try {
      if (editingId) {
        const resolvedEditKind = formKind === "auto" ? (isGlobal ? "fact" : "insight") : formKind;
        await api.updateMemory({
          vault_id: targetId,
          note_id: editingId,
          kind: resolvedEditKind,
          ...(isGlobal ? { scope: formScope, project: formProject.trim() } : {}),
          text: rawText,
          triggers: splitCsv(formTriggers),
          why: formWhy.trim(),
          tags: splitCsv(formTags),
          ...(formOccurredStart !== origOccurredStartDate
            ? { occurred_start: formOccurredStart.trim() }
            : {}),
          ...(formOccurredEnd !== origOccurredEndDate
            ? { occurred_end: formOccurredEnd.trim() }
            : {}),
          ...(isGlobal ? { pinned: formPinned } : { related_sources: splitCsv(formSources) }),
        });
        onToast("success", "已更新记忆");
        resetForm();
        await loadMemories();
        onRefresh();
      } else {
        const wasAutoKind = formKind === "auto";
        const effectiveKind = wasAutoKind ? (isGlobal ? "fact" : "insight") : formKind;
        const manualTriggers = splitCsv(formTriggers);
        const manualTags = splitCsv(formTags);
        const wasManualPinned = formPinned;
        const savedTargetId = targetId;
        const alreadyAiFilled = aiFilledText === rawText && !wasAutoKind;

        const res = await api.createMemory({
          vault_id: savedTargetId,
          kind: effectiveKind,
          ...(isGlobal ? { scope: formScope, project: formProject.trim() || undefined } : {}),
          text: rawText,
          triggers: manualTriggers,
          why: formWhy.trim() || undefined,
          tags: manualTags,
          ...(formOccurredStart.trim() ? { occurred_start: formOccurredStart.trim() } : {}),
          ...(formOccurredEnd.trim() ? { occurred_end: formOccurredEnd.trim() } : {}),
          ...(isGlobal
            ? { pinned: formPinned ? true : undefined }
            : { related_sources: splitCsv(formSources) }),
        });

        resetForm();
        await loadMemories();
        onRefresh();

        const shouldAutoEnrich =
          !alreadyAiFilled && (wasAutoKind || manualTriggers.length === 0 || manualTags.length === 0);

        if (res.conflict_ids && res.conflict_ids.length > 0) {
          setShowConflicts(true);
        }

        if (shouldAutoEnrich && llmCompiler?.ready && res.note_id) {
          onToast(
            "success",
            res.action === "merged"
              ? "已合并相似记忆，AI 正在自动补全..."
              : res.action === "superseded"
                ? "已保存新记忆并自动替代旧条，AI 正在补全..."
                : "已保存记忆，AI 正在自动判断类型并补全触发词...",
          );
          const nid = res.note_id;
          setEnrichingIds((prev) => (prev.includes(nid) ? prev : [...prev, nid]));
          void api
            .enrichMemory({
              vault_id: savedTargetId,
              note_id: nid,
              auto_kind: wasAutoKind,
              auto_pinned: wasAutoKind && !wasManualPinned,
              overwrite_existing: false,
            })
            .then(async (enriched) => {
              onToast(
                "success",
                `AI 补全完成：归类为「${KIND_LABELS[enriched.kind] || enriched.kind}」，触发词 ${(enriched.triggers || []).length} 个`,
              );
              await loadMemories();
              onRefresh();
            })
            .catch((err) => {
              const msg = err instanceof Error ? err.message : String(err);
              onToast("error", `记忆已保存，但 AI 自动补全失败：${msg}`);
            })
            .finally(() => {
              setEnrichingIds((prev) => prev.filter((id) => id !== nid));
            });
        } else if (res.conflict_ids && res.conflict_ids.length > 0) {
          onToast("info", "已保存记忆，检测到疑似新旧冲突，请在上方「待裁决冲突」中处理");
        } else if (wasAutoKind && !llmCompiler?.ready) {
          onToast("info", "已保存记忆（配置整理大模型后可自动判断类型与触发词）");
        } else {
          onToast(
            "success",
            res.action === "merged"
              ? "已自动合并到相似记忆"
              : res.action === "superseded"
                ? "已保存新记忆，并自动替代了旧记忆"
                : "已保存新记忆",
          );
        }
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  const handleToggleMount = async () => {
    const next = !mcpEnabled;
    setBusy("sync");
    try {
      await api.saveMemorySettings(next, true);
      setMcpEnabled(next);
      onToast(
        "success",
        next
          ? "已启用并挂载 wiki-memory 到本机 AI 工具（重启工具即生效）"
          : "已关闭并从本机 AI 工具卸载 wiki-memory",
      );
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  const handleLint = async () => {
    setBusy("lint");
    try {
      const rep = await api.lintMemory(targetId, true);
      setLintReport(rep);
      setDreamReport(null);
      onToast(
        "success",
        `体检完成：活跃 ${rep.active_count} 条，过期归档 ${rep.expired_archived.length} 条，缺触发词 ${rep.thin_triggers_count} 条`,
      );
      await loadMemories();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  const handleDream = async (dryRun: boolean) => {
    if (!llmCompiler?.ready) {
      onOpenAgentConfig();
      onToast("info", "请先配置整理大模型 API Key");
      return;
    }
    setBusy("dream");
    try {
      const rep = await api.dreamMemory(targetId, dryRun);
      setDreamReport(rep);
      setLintReport(null);
      onToast(
        "success",
        dryRun
          ? `AI 整理预览：拟补充触发词 ${rep.enriched.length} 条，合并 ${rep.merged.length} 组`
          : `AI 整理完成：补充触发词 ${rep.enriched.length} 条，合并 ${rep.merged.length} 组`,
      );
      if (!dryRun) {
        await loadMemories();
        onRefresh();
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  const handleImportJson = async () => {
    const raw = importText.trim();
    if (!raw) return;
    setBusy("import");
    try {
      const parsed: unknown = JSON.parse(raw);
      const list = Array.isArray(parsed)
        ? parsed
        : parsed && typeof parsed === "object" && Array.isArray((parsed as { memories?: unknown[] }).memories)
          ? (parsed as { memories: unknown[] }).memories
          : [];
      if (list.length === 0) {
        throw new Error("未检测到有效的记忆数组（支持 JSON 数组或 { memories: [...] }）");
      }
      const res = await api.importMemory(targetId, list);
      setImportText("");
      setShowImport(false);
      onToast("success", `已成功导入 ${res.imported_count} 条记忆`);
      await loadMemories();
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  const handleProjectStatusChange = async (
    projectKey: string,
    nextStatus: "active" | "dormant" | "archived",
  ) => {
    setProjectBusyKey(projectKey);
    try {
      await api.setMemoryProjectStatus(projectKey, nextStatus);
      const label = nextStatus === "active" ? "活跃" : nextStatus === "dormant" ? "休眠" : "封存";
      onToast("success", `已将项目标记为「${label}」`);
      await loadMemories();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setProjectBusyKey("");
    }
  };

  const handleResolveConflict = async (
    conflictId: string,
    decision: "replace" | "coexist" | "discard_new",
  ) => {
    setConflictBusyId(conflictId);
    try {
      await api.resolveMemoryConflict(targetId, conflictId, decision);
      const label =
        decision === "replace"
          ? "以新代旧（旧条已标记被替代）"
          : decision === "coexist"
            ? "已设为两条并存"
            : "已放弃并归档新记忆";
      onToast("success", `冲突已裁决：${label}`);
      await loadMemories();
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setConflictBusyId("");
    }
  };

  return (
    <div className="flex min-w-0 flex-1 flex-col overflow-y-auto bg-[var(--bg-surface)]">
      <div className="mx-auto w-full max-w-6xl space-y-5 px-4 py-6 sm:px-6">
        {/* Top Header & Global MCP Mount Bar */}
        <div className="flex flex-wrap items-start justify-between gap-4 rounded-2xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4 sm:p-5">
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="text-[17px] font-bold text-[var(--ink-primary)]">
                Agent 记忆中心
              </h1>
              <span className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-0.5 font-mono text-[11px] text-[var(--ink-secondary)]">
                wiki-memory
              </span>
              {mountedClientCount > 0 && (
                <span className="rounded-md bg-emerald-50 px-2 py-0.5 text-[11px] font-semibold text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300">
                  已接入 {mountedClientCount} 款 AI 工具
                </span>
              )}
            </div>
            <p className="text-xs text-[var(--ink-secondary)]">
              跨项目、跨 AI 客户端共享的统一个人与项目记忆（零 Embedding · Core 常驻 + 举一反三触发词 + 定期整理）。
              {memoryRoot ? ` 存储目录：${memoryRoot}` : ""}
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={busy !== ""}
              onClick={() => void handleToggleMount()}
              className={`inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-semibold transition ${
                mcpEnabled
                  ? "border-emerald-300 bg-emerald-50 text-emerald-800 hover:bg-emerald-100/70 dark:border-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-200"
                  : "border-[var(--accent)] bg-[var(--accent)] text-white hover:bg-[var(--accent-hover)]"
              } disabled:opacity-50`}
            >
              {mcpEnabled ? <Check className="h-3.5 w-3.5" /> : <Plus className="h-3.5 w-3.5" />}
              {mcpEnabled ? "✓ 已挂载到本机 AI 工具（点击卸载）" : "一键挂载 wiki-memory 到 AI 工具"}
            </button>
            <button
              type="button"
              onClick={() => setShowCore((v) => !v)}
              className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
            >
              <Eye className="h-3.5 w-3.5" />
              {showCore ? "收起 CORE.md" : "查看 CORE.md"}
            </button>
            {isGlobal && (
              <button
                type="button"
                onClick={() => setShowPortrait((v) => !v)}
                className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 text-xs font-medium transition ${
                  showPortrait
                    ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                    : "border-[var(--border-strong)] bg-[var(--bg-surface)] text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                }`}
              >
                <UserCheck className="h-3.5 w-3.5" />
                {showPortrait ? "收起画像" : "查看画像"}
              </button>
            )}
            <button
              type="button"
              onClick={() => setShowImport((v) => !v)}
              className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
            >
              <Upload className="h-3.5 w-3.5" />
              导入 JSON
            </button>
          </div>
        </div>

        {/* Target Selector & Maintenance Actions */}
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="font-medium text-[var(--ink-secondary)]">记忆库：</span>
            <select
              value={targetId}
              onChange={(e) => {
                const next = e.target.value;
                setTargetId(next);
                setEditingId(null);
                setFormKind("auto");
                setShowAdvanced(false);
                setAiFilledText("");
                setLintReport(null);
                setDreamReport(null);
                if (next !== "__global__") {
                  setShowProjects(false);
                  setShowPortrait(false);
                  setPortrait(null);
                }
              }}
              className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-semibold text-[var(--ink-primary)]"
            >
              <option value="__global__">个人全局与项目记忆（默认）</option>
              {localVaults.map((v) => (
                <option key={v.id} value={v.id}>
                  知识库：{v.name}（活跃 {v.active_memory_notes}）
                </option>
              ))}
            </select>
            <span className="ml-1 text-[var(--ink-muted)]">
              生效 {counts.active ?? 0} · 置顶 {counts.pinned ?? 0} · 已替代 {counts.superseded ?? 0}
            </span>
          </div>

          <div className="flex flex-wrap items-center gap-1.5">
            {isGlobal && (
              <button
                type="button"
                onClick={() => setShowProjects((v) => !v)}
                className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 transition ${
                  showProjects
                    ? "border-[var(--accent)] bg-[var(--accent-soft)] font-semibold text-[var(--accent)]"
                    : "border-[var(--border-strong)] bg-[var(--bg-surface)] text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                }`}
              >
                <FolderArchive className="h-3.5 w-3.5" />
                项目状态
                <span
                  className={`rounded-full px-1.5 py-0.5 text-[10px] font-semibold ${
                    inactiveProjectCount > 0
                      ? "bg-amber-100 text-amber-800 dark:bg-amber-900/60 dark:text-amber-200"
                      : "bg-[var(--bg-muted)] text-[var(--ink-muted)]"
                  }`}
                >
                  {projects.length}
                  {inactiveProjectCount > 0 ? ` · ${inactiveProjectCount}静默` : ""}
                </span>
              </button>
            )}
            <button
              type="button"
              onClick={() => setShowConflicts((v) => !v)}
              className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 transition ${
                showConflicts
                  ? "border-[var(--accent)] bg-[var(--accent-soft)] font-semibold text-[var(--accent)]"
                  : conflicts.length > 0
                    ? "border-amber-300 bg-amber-50/70 font-semibold text-amber-800 hover:bg-amber-100/70 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-200"
                    : "border-[var(--border-strong)] bg-[var(--bg-surface)] text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
              }`}
            >
              <AlertTriangle className="h-3.5 w-3.5" />
              待裁决冲突
              {conflicts.length > 0 && (
                <span className="rounded-full bg-amber-200/90 px-1.5 py-0.5 text-[10px] font-bold text-amber-950 dark:bg-amber-800 dark:text-amber-100">
                  {conflicts.length}
                </span>
              )}
            </button>
            <button
              type="button"
              disabled={busy !== ""}
              onClick={() => void handleLint()}
              className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] disabled:opacity-40"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${busy === "lint" ? "animate-spin" : ""}`} />
              体检 (Lint)
            </button>
            <button
              type="button"
              disabled={busy !== ""}
              onClick={() => void handleDream(true)}
              className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] disabled:opacity-40"
            >
              <Sparkles className="h-3.5 w-3.5" />
              AI 整理预览
            </button>
            <button
              type="button"
              disabled={busy !== ""}
              onClick={() => void handleDream(false)}
              className="inline-flex items-center gap-1 rounded-lg bg-[var(--accent)] px-3 py-1.5 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-40"
            >
              {busy === "dream" ? "整理中..." : "执行 AI 整理"}
            </button>
          </div>
        </div>

        {/* Optional Collapsible Drawers: CORE.md / Import / Lint / Dream */}
        {showCore && (
          <div className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-4 text-xs">
            <div className="mb-2 flex items-center justify-between font-semibold text-[var(--ink-primary)]">
              <span>常驻核心记忆摘要（CORE.md）</span>
              <button type="button" onClick={() => setShowCore(false)} className="text-[var(--ink-muted)] hover:text-[var(--ink-primary)]">
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
            <pre className="max-h-64 overflow-auto whitespace-pre-wrap rounded-lg bg-[var(--bg-subtle)] p-3 font-mono text-[11px] text-[var(--ink-secondary)]">
              {coreMd || "暂无核心记忆"}
            </pre>
          </div>
        )}

        {isGlobal && (
          <MemoryPortraitPanel
            portrait={portrait}
            expanded={showPortrait}
            onToggleExpanded={() => setShowPortrait((v) => !v)}
            llmReady={Boolean(llmCompiler?.ready)}
            onOpenAgentConfig={onOpenAgentConfig}
            onPortraitUpdated={(next) => setPortrait(next)}
            onToast={onToast}
          />
        )}

        {showImport && (
          <div className="space-y-2.5 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4 text-xs">
            <div className="flex items-center justify-between font-semibold text-[var(--ink-primary)]">
              <span>导入 JSON 记忆（兼容 magpie-memory 导出格式）</span>
              <button type="button" onClick={() => setShowImport(false)} className="text-[var(--ink-muted)] hover:text-[var(--ink-primary)]">
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
            <textarea
              rows={4}
              value={importText}
              onChange={(e) => setImportText(e.target.value)}
              placeholder='粘贴 JSON，如 [{"text": "...", "kind": "preference", "scope": "global"}] 或 {"memories": [...]}'
              className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] p-2.5 font-mono text-[11px] text-[var(--ink-primary)]"
            />
            <div className="flex justify-end gap-2">
              <button
                type="button"
                disabled={!importText.trim() || busy === "import"}
                onClick={() => void handleImportJson()}
                className="rounded-lg bg-[var(--accent)] px-3 py-1.5 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-40"
              >
                {busy === "import" ? "导入中..." : "确认导入"}
              </button>
            </div>
          </div>
        )}

        {showProjects && isGlobal && (
          <div className="space-y-3 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <span className="font-semibold text-[var(--ink-primary)]">
                  项目记忆生命周期（90 天无活跃或本地目录已删除自动转休眠）
                </span>
                <p className="mt-0.5 text-[11px] text-[var(--ink-muted)]">
                  休眠项目在日常检索默认过滤，在对话中直接点名该项目仍可召回；封存项目仅查历史时可见。两类均不删除原始 Markdown 文件。
                </p>
              </div>
              <button
                type="button"
                onClick={() => setShowProjects(false)}
                className="text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>

            {projects.length === 0 ? (
              <div className="rounded-lg border border-dashed border-[var(--border-strong)] p-4 text-center text-[11px] text-[var(--ink-muted)]">
                暂无按项目隔离的记忆记录
              </div>
            ) : (
              <div className="space-y-2">
                {projects.map((p) => {
                  const reasonText = formatProjectReason(p.reason);
                  const isBusy = projectBusyKey === p.project;
                  return (
                    <div
                      key={p.project}
                      className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-3 py-2.5"
                    >
                      <div className="min-w-0 flex-1 space-y-0.5">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="font-semibold text-[var(--ink-primary)]">
                            {p.display_name || p.project}
                          </span>
                          <span
                            className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                              p.status === "active"
                                ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300"
                                : p.status === "dormant"
                                  ? "bg-amber-100 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300"
                                  : "bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300"
                            }`}
                          >
                            {p.status === "active" ? "活跃" : p.status === "dormant" ? "已休眠" : "已封存"}
                          </span>
                          {reasonText && (
                            <span className="text-[11px] text-[var(--ink-muted)]">
                              · {reasonText}
                            </span>
                          )}
                        </div>
                        <div className="flex flex-wrap items-center gap-2 text-[11px] text-[var(--ink-muted)]">
                          <span className="font-mono">{p.project}</span>
                          <span>· 生效 {p.active_notes} 条</span>
                          {p.last_active_at && (
                            <span>· 最近活跃 {formatShanghaiDateTime(p.last_active_at)}</span>
                          )}
                        </div>
                      </div>

                      <div className="flex flex-wrap items-center gap-1.5">
                        <button
                          type="button"
                          onClick={() => {
                            setScopeFilter("project");
                            setQueryText(p.project);
                            setShowProjects(false);
                          }}
                          className="rounded-md border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2 py-1 text-[11px] text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                        >
                          筛选记忆
                        </button>
                        {p.status === "active" ? (
                          <>
                            <button
                              type="button"
                              disabled={isBusy}
                              onClick={() => void handleProjectStatusChange(p.project, "dormant")}
                              className="rounded-md border border-amber-300 bg-amber-50/70 px-2 py-1 text-[11px] font-medium text-amber-800 hover:bg-amber-100 disabled:opacity-40 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-200"
                            >
                              休眠
                            </button>
                            <button
                              type="button"
                              disabled={isBusy}
                              onClick={() => void handleProjectStatusChange(p.project, "archived")}
                              className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] disabled:opacity-40"
                            >
                              封存
                            </button>
                          </>
                        ) : (
                          <>
                            <button
                              type="button"
                              disabled={isBusy}
                              onClick={() => void handleProjectStatusChange(p.project, "active")}
                              className="rounded-md border border-emerald-300 bg-emerald-50/70 px-2 py-1 text-[11px] font-semibold text-emerald-800 hover:bg-emerald-100 disabled:opacity-40 dark:border-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-200"
                            >
                              {p.status === "dormant" ? "重新激活" : "恢复活跃"}
                            </button>
                            {p.status === "dormant" && (
                              <button
                                type="button"
                                disabled={isBusy}
                                onClick={() => void handleProjectStatusChange(p.project, "archived")}
                                className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] disabled:opacity-40"
                              >
                                彻底封存
                              </button>
                            )}
                          </>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        )}

        {showConflicts && (
          <div className="space-y-3 rounded-xl border border-amber-300/80 bg-amber-50/30 p-4 text-xs dark:border-amber-800/80 dark:bg-amber-950/20">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <span className="font-semibold text-[var(--ink-primary)]">
                  待裁决记忆冲突（受信任/置顶护栏拦截或存在相似旧条目）
                </span>
                <p className="mt-0.5 text-[11px] text-[var(--ink-muted)]">
                  选择「以新代旧」将自动把旧条标记为已被替代；若两段经验各自适用不同场景可点「两条并存」。
                </p>
              </div>
              <button
                type="button"
                onClick={() => setShowConflicts(false)}
                className="text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </div>

            {conflicts.length === 0 ? (
              <div className="rounded-lg border border-dashed border-[var(--border-strong)] bg-[var(--bg-surface)] p-4 text-center text-[11px] text-[var(--ink-muted)]">
                当前没有待处理的新旧记忆冲突
              </div>
            ) : (
              <div className="space-y-2.5">
                {conflicts.map((c) => {
                  const badge = formatConflictReason(c);
                  const isBusy = conflictBusyId === c.conflict_id;
                  return (
                    <div
                      key={c.conflict_id}
                      className="space-y-2.5 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] p-3"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span
                            className={`rounded px-2 py-0.5 text-[11px] font-semibold ${
                              badge.isGuard
                                ? "bg-amber-100 text-amber-900 dark:bg-amber-900/60 dark:text-amber-200"
                                : "bg-sky-100 text-sky-900 dark:bg-sky-900/60 dark:text-sky-200"
                            }`}
                          >
                            {badge.label}
                          </span>
                          <span className="rounded bg-[var(--bg-muted)] px-1.5 py-0.5 font-mono text-[11px] text-[var(--ink-secondary)]">
                            {c.scope}
                            {c.project ? `:${c.project}` : ""}
                          </span>
                        </div>
                        <span className="font-mono text-[11px] text-[var(--ink-muted)]">
                          {formatShanghaiDateTime(c.created_at)}
                        </span>
                      </div>

                      <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
                        <div className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] p-2.5">
                          <div className="mb-1 flex items-center justify-between text-[11px] text-[var(--ink-muted)]">
                            <span className="font-semibold text-[var(--ink-secondary)]">原有记忆</span>
                            <span className="font-mono">{c.old_id}</span>
                          </div>
                          <p className="text-xs leading-relaxed text-[var(--ink-primary)]">
                            {c.old_note?.text || "（记忆内容不可用）"}
                          </p>
                        </div>
                        <div className="rounded-lg border border-[var(--accent)]/40 bg-[var(--accent-soft)]/30 p-2.5">
                          <div className="mb-1 flex items-center justify-between text-[11px] text-[var(--ink-muted)]">
                            <span className="font-semibold text-[var(--accent)]">新写入记忆</span>
                            <span className="font-mono">{c.new_id}</span>
                          </div>
                          <p className="text-xs leading-relaxed text-[var(--ink-primary)]">
                            {c.new_note?.text || "（记忆内容不可用）"}
                          </p>
                        </div>
                      </div>

                      <div className="flex flex-wrap items-center justify-end gap-2">
                        <button
                          type="button"
                          disabled={isBusy}
                          onClick={() => void handleResolveConflict(c.conflict_id, "replace")}
                          className="rounded-lg bg-[var(--accent)] px-3 py-1.5 text-[11px] font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-40"
                        >
                          以新代旧
                        </button>
                        <button
                          type="button"
                          disabled={isBusy}
                          onClick={() => void handleResolveConflict(c.conflict_id, "coexist")}
                          className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-[11px] font-medium text-[var(--ink-primary)] hover:bg-[var(--bg-muted)] disabled:opacity-40"
                        >
                          两条并存
                        </button>
                        <button
                          type="button"
                          disabled={isBusy}
                          onClick={() => void handleResolveConflict(c.conflict_id, "discard_new")}
                          className="rounded-lg border border-rose-300 bg-rose-50/70 px-3 py-1.5 text-[11px] font-medium text-rose-700 hover:bg-rose-100 disabled:opacity-40 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300"
                        >
                          放弃新条
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        )}

        {lintReport && (
          <div className="rounded-xl border border-sky-300 bg-sky-50/50 p-3 text-xs text-sky-900 dark:border-sky-800 dark:bg-sky-950/30 dark:text-sky-200">
            <div className="flex items-center justify-between font-semibold">
              <span>
                体检结果：活跃 {lintReport.active_count} 条 · 缺触发词 {lintReport.thin_triggers_count} 条 · 疑似重复 {lintReport.duplicate_clusters.length} 组 · 过期归档 {lintReport.expired_archived.length} 条
                {lintReport.projects
                  ? ` · 休眠项目 ${lintReport.projects.dormant_count} 个`
                  : ""}
                {typeof lintReport.open_conflicts_count === "number"
                  ? ` · 待裁决冲突 ${lintReport.open_conflicts_count} 处`
                  : ""}
              </span>
              <button type="button" onClick={() => setLintReport(null)} className="opacity-70 hover:opacity-100">
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>
        )}

        {dreamReport && (
          <div className="rounded-xl border border-violet-300 bg-violet-50/50 p-3 text-xs text-violet-900 dark:border-violet-800 dark:bg-violet-950/30 dark:text-violet-200">
            <div className="flex items-center justify-between font-semibold">
              <span>
                {dreamReport.dry_run ? "AI 整理预览" : "AI 整理已完成"}：
                补充触发词 {dreamReport.enriched.length} 条 · 合并 {dreamReport.merged.length} 组 · 发现冲突 {dreamReport.conflicts.length} 处
              </span>
              <button type="button" onClick={() => setDreamReport(null)} className="opacity-70 hover:opacity-100">
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
            {dreamReport.conflicts.length > 0 && (
              <ul className="mt-1.5 list-disc pl-4 text-[11px]">
                {dreamReport.conflicts.map((c, idx) => (
                  <li key={idx}>{c.summary} ({c.ids.join(", ")})</li>
                ))}
              </ul>
            )}
          </div>
        )}

        {/* Main 2-Column Workspace */}
        <div className="grid grid-cols-1 gap-5 xl:grid-cols-12">
          {/* Left: Create / Edit Form */}
          <div className="space-y-3 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4 text-xs xl:col-span-5">
            <div className="flex items-center justify-between">
              <span className="font-bold text-[var(--ink-primary)]">
                {editingId ? `编辑记忆 (${editingId})` : isGlobal ? "新增个人 / 项目记忆" : "新增知识库记忆 / 纠错"}
              </span>
              {editingId && (
                <button
                  type="button"
                  onClick={resetForm}
                  className="text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
                >
                  取消编辑
                </button>
              )}
            </div>

            <select
              value={formKind}
              onChange={(e) => setFormKind(e.target.value)}
              className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--ink-primary)]"
            >
              {!editingId && (
                <option value="auto">✨ AI 自动判断类型（推荐）</option>
              )}
              {isGlobal ? (
                <>
                  <option value="preference">偏好习惯（自动常驻 Core）</option>
                  <option value="rule">硬性规则（自动常驻 Core）</option>
                  <option value="profile">个人画像（自动常驻 Core）</option>
                  <option value="fact">项目 / 领域事实</option>
                  <option value="procedure">实操流程 / 避坑指南</option>
                  <option value="reference">资源入口 / 参考索引</option>
                  <option value="episode">阶段记录 / 决策背景</option>
                </>
              ) : (
                <>
                  <option value="errata">原件纠错（搜索时优先挂在原件上）</option>
                  <option value="insight">经验与备忘</option>
                  <option value="decision">重要结论 / 决策</option>
                  <option value="glossary">专有名词解释</option>
                  <option value="procedure">实操流程 / 避坑指南</option>
                </>
              )}
            </select>

            {isGlobal && (
              <div className="grid grid-cols-2 gap-2">
                <select
                  value={formScope}
                  onChange={(e) => setFormScope(e.target.value as "global" | "project" | "agent")}
                  className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
                >
                  <option value="global">全局通用 (global)</option>
                  <option value="project">指定项目 (project)</option>
                  <option value="agent">特定客户端 (agent)</option>
                </select>
                <input
                  value={formProject}
                  onChange={(e) => setFormProject(e.target.value)}
                  disabled={formScope !== "project"}
                  placeholder="项目路径或 github.com/u/repo"
                  className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)] disabled:opacity-40"
                />
              </div>
            )}

            <textarea
              rows={4}
              value={formText}
              onChange={(e) => setFormText(e.target.value)}
              placeholder="直接写下想记住的偏好、规则、事实或踩坑经验…（类型/触发词/标签可交给 AI 自动填写）"
              className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] p-2.5 text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
            />

            {(() => {
              const filledCount =
                (formTriggers.trim() ? 1 : 0) +
                (formWhy.trim() ? 1 : 0) +
                (formTags.trim() ? 1 : 0) +
                (formOccurredStart.trim() ? 1 : 0) +
                (formOccurredEnd.trim() ? 1 : 0) +
                (!isGlobal && formSources.trim() ? 1 : 0) +
                (isGlobal && formPinned ? 1 : 0);
              return (
                <div className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)]/70">
                  <button
                    type="button"
                    onClick={() => setShowAdvanced((v) => !v)}
                    className="flex w-full items-center justify-between px-2.5 py-1.5 text-[11px] font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                  >
                    <span className="inline-flex items-center gap-1">
                      {showAdvanced ? (
                        <ChevronDown className="h-3.5 w-3.5" />
                      ) : (
                        <ChevronRight className="h-3.5 w-3.5" />
                      )}
                      高级字段（可选 · 留空时保存后由 AI 自动补全）
                    </span>
                    {!showAdvanced && filledCount > 0 && (
                      <span className="rounded-full bg-[var(--accent-soft)] px-1.5 py-0.5 text-[10px] font-semibold text-[var(--accent)]">
                        已填 {filledCount} 项
                      </span>
                    )}
                  </button>
                  {showAdvanced && (
                    <div className="space-y-2 border-t border-[var(--border-default)] p-2.5">
                      <input
                        value={formTriggers}
                        onChange={(e) => setFormTriggers(e.target.value)}
                        placeholder="举一反三触发词（推荐 3-8 个口语别名/场景，逗号隔开）"
                        className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--ink-primary)]"
                      />
                      <input
                        value={formWhy}
                        onChange={(e) => setFormWhy(e.target.value)}
                        placeholder="原因 / 纠偏背景（可选）"
                        className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--ink-primary)]"
                      />
                      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                        <label className="space-y-1 text-[11px] text-[var(--ink-secondary)]">
                          <span className="flex items-center justify-between">
                            <span>事件开始日期（可选）</span>
                            {formOccurredStart && (
                              <button
                                type="button"
                                onClick={() => setFormOccurredStart("")}
                                className="text-[10.5px] text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
                              >
                                清空
                              </button>
                            )}
                          </span>
                          <input
                            type="date"
                            value={formOccurredStart}
                            onChange={(e) => setFormOccurredStart(e.target.value)}
                            className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
                          />
                        </label>
                        <label className="space-y-1 text-[11px] text-[var(--ink-secondary)]">
                          <span className="flex items-center justify-between">
                            <span>事件结束日期（可选）</span>
                            {formOccurredEnd && (
                              <button
                                type="button"
                                onClick={() => setFormOccurredEnd("")}
                                className="text-[10.5px] text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
                              >
                                清空
                              </button>
                            )}
                          </span>
                          <input
                            type="date"
                            value={formOccurredEnd}
                            onChange={(e) => setFormOccurredEnd(e.target.value)}
                            className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
                          />
                        </label>
                      </div>
                      {!isGlobal && (
                        <input
                          value={formSources}
                          onChange={(e) => setFormSources(e.target.value)}
                          placeholder="关联文档/Wiki路径（可选，逗号分隔）"
                          className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 font-mono text-xs text-[var(--ink-primary)]"
                        />
                      )}
                      <div className="flex items-center gap-2">
                        <input
                          value={formTags}
                          onChange={(e) => setFormTags(e.target.value)}
                          placeholder="标签（可选，逗号分隔）"
                          className="flex-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--ink-primary)]"
                        />
                        {isGlobal && (
                          <label className="flex items-center gap-1.5 whitespace-nowrap text-xs text-[var(--ink-secondary)]">
                            <input
                              type="checkbox"
                              checked={formPinned}
                              onChange={(e) => setFormPinned(e.target.checked)}
                            />
                            置顶 Core
                          </label>
                        )}
                      </div>
                    </div>
                  )}
                </div>
              );
            })()}

            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={!formText.trim() || busy === "autofill" || busy === "save"}
                onClick={() => void handleAutofill()}
                title="先预览 AI 自动判断的类型、触发词与标签"
                className="inline-flex items-center justify-center gap-1.5 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-2 text-xs font-semibold text-[var(--ink-primary)] hover:bg-[var(--bg-muted)] disabled:opacity-40"
              >
                <Sparkles className={`h-3.5 w-3.5 text-[var(--accent)] ${busy === "autofill" ? "animate-pulse" : ""}`} />
                {busy === "autofill" ? "AI 填写中..." : "AI 帮填"}
              </button>
              <button
                type="button"
                disabled={!formText.trim() || busy === "save" || busy === "autofill"}
                onClick={() => void handleSubmit()}
                className="inline-flex flex-1 items-center justify-center gap-1.5 rounded-lg bg-[var(--accent)] py-2 text-xs font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-40"
              >
                <Plus className="h-3.5 w-3.5" />
                {busy === "save" ? "保存中..." : editingId ? "保存修改" : "保存记忆"}
              </button>
            </div>
          </div>

          {/* Right: Filters & Memory Cards */}
          <div className="space-y-3 xl:col-span-7">
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <select
                value={statusFilter}
                onChange={(e) => setStatusFilter(e.target.value)}
                className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
              >
                <option value="active">生效中</option>
                <option value="superseded">已被替代</option>
                <option value="consolidated">已沉淀</option>
                <option value="archived">已归档</option>
                <option value="all">全部状态</option>
              </select>
              {isGlobal && (
                <select
                  value={scopeFilter}
                  onChange={(e) => setScopeFilter(e.target.value)}
                  className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
                >
                  <option value="all">全部作用域</option>
                  <option value="global">全局 (global)</option>
                  <option value="project">项目 (project)</option>
                  <option value="agent">客户端 (agent)</option>
                </select>
              )}
              <select
                value={kindFilter}
                onChange={(e) => setKindFilter(e.target.value)}
                className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
              >
                <option value="all">全部类型</option>
                {Object.entries(KIND_LABELS).map(([k, lbl]) => (
                  <option key={k} value={k}>
                    {lbl}
                  </option>
                ))}
              </select>
              <select
                value={sortBy}
                onChange={(e) => setSortBy(e.target.value as MemorySortOption)}
                aria-label="记忆时间排序"
                className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
              >
                <option value="updated_desc">最近更新（新→旧）</option>
                <option value="updated_asc">最早更新（旧→新）</option>
                <option value="created_desc">最近创建（新→旧）</option>
                <option value="created_asc">最早创建（旧→新）</option>
                <option value="default">默认（置顶优先）</option>
              </select>
              <input
                value={queryText}
                onChange={(e) => setQueryText(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && void loadMemories()}
                placeholder="按正文/触发词/项目筛选（回车搜索）..."
                className="min-w-[140px] flex-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
              />
            </div>

            <div className="flex flex-wrap items-center gap-2 rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)]/60 px-2.5 py-2 text-[11px]">
              <span className="inline-flex items-center gap-1 font-medium text-[var(--ink-secondary)]">
                <Calendar className="h-3.5 w-3.5 text-[var(--ink-muted)]" />
                时间筛选
              </span>
              <label className="inline-flex items-center gap-1.5 text-[var(--ink-secondary)]" title="只看该日期及之前生效的记忆">
                <span>当时视角</span>
                <input
                  type="date"
                  aria-label="当时视角日期"
                  value={asOf}
                  onChange={(e) => setAsOf(e.target.value)}
                  className="rounded-md border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] text-[var(--ink-primary)]"
                />
              </label>
              <label className="inline-flex items-center gap-1.5 text-[var(--ink-secondary)]" title="筛选事件时间不早于该日期的记忆">
                <span>事件起</span>
                <input
                  type="date"
                  aria-label="事件开始日期筛选"
                  value={timeFrom}
                  onChange={(e) => setTimeFrom(e.target.value)}
                  className="rounded-md border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] text-[var(--ink-primary)]"
                />
              </label>
              <label className="inline-flex items-center gap-1.5 text-[var(--ink-secondary)]" title="筛选事件时间不晚于该日期的记忆">
                <span>事件止</span>
                <input
                  type="date"
                  aria-label="事件结束日期筛选"
                  value={timeTo}
                  onChange={(e) => setTimeTo(e.target.value)}
                  className="rounded-md border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] text-[var(--ink-primary)]"
                />
              </label>
              {(asOf || timeFrom || timeTo) && (
                <button
                  type="button"
                  onClick={() => {
                    setAsOf("");
                    setTimeFrom("");
                    setTimeTo("");
                  }}
                  className="ml-auto inline-flex items-center gap-1 rounded-md border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                >
                  <X className="h-3 w-3" />
                  清空时间
                </button>
              )}
              {timeFrom && timeTo && timeFrom > timeTo && (
                <span className="w-full text-[11px] text-amber-700 dark:text-amber-300">
                  开始日期晚于结束日期，请核对时间范围
                </span>
              )}
            </div>

            {loading ? (
              <div className="rounded-xl border border-[var(--border-default)] p-8 text-center text-xs text-[var(--ink-muted)]">
                加载中...
              </div>
            ) : items.length === 0 ? (
              <div className="rounded-xl border border-dashed border-[var(--border-strong)] p-8 text-center text-xs text-[var(--ink-muted)]">
                当前筛选条件下暂无记忆记录
              </div>
            ) : (
              <div className="space-y-2.5">
                {items.map((m) => {
                  const proofBadge = formatProofBadge(m.proof_count);
                  const occurredLabel = formatOccurredRange(m.occurred_start, m.occurred_end);
                  const evolutionList = Array.isArray(m.evolution) ? m.evolution : [];
                  const evoOpen = Boolean(expandedEvolutionIds[m.note_id]);
                  return (
                  <div
                    key={m.note_id}
                    title={m.note_id}
                    className={`rounded-xl border p-3.5 text-xs ${
                      m.kind === "errata"
                        ? "border-amber-300 bg-amber-50/50 dark:border-amber-700 dark:bg-amber-950/30"
                        : "border-[var(--border-default)] bg-[var(--bg-surface)]"
                    }`}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span
                          className={`rounded px-2 py-0.5 text-xs font-semibold ${
                            m.kind === "errata"
                              ? "bg-amber-100 text-amber-900 dark:bg-amber-900/60 dark:text-amber-200"
                              : "bg-[var(--accent-soft)] text-[var(--accent)]"
                          }`}
                        >
                          {KIND_LABELS[m.kind] || m.kind}
                        </span>
                        {proofBadge && (
                          <span
                            title={`已被独立印证 ${m.proof_count} 次`}
                            className="rounded-full bg-emerald-100 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300"
                          >
                            {proofBadge}
                          </span>
                        )}
                        {occurredLabel && (
                          <span
                            title={`事件发生时间：${m.occurred_start || "未指定"} ~ ${m.occurred_end || "未指定"}`}
                            className="inline-flex items-center gap-1 rounded bg-sky-50 px-1.5 py-0.5 text-[11px] text-sky-800 dark:bg-sky-950/50 dark:text-sky-300"
                          >
                            <Calendar className="h-3 w-3" />
                            {occurredLabel}
                          </span>
                        )}
                        {m.scope && m.scope !== "vault" && (
                          <span className="rounded bg-[var(--bg-muted)] px-1.5 py-0.5 font-mono text-[11px] text-[var(--ink-secondary)]">
                            {m.scope}
                            {m.project ? `:${m.project}` : ""}
                          </span>
                        )}
                        {m.scope === "project" && m.project && projectStatusMap[m.project]?.status === "dormant" && (
                          <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[11px] font-medium text-amber-800 dark:bg-amber-950/60 dark:text-amber-300">
                            项目已休眠
                          </span>
                        )}
                        {m.scope === "project" && m.project && projectStatusMap[m.project]?.status === "archived" && (
                          <span className="rounded bg-slate-200 px-1.5 py-0.5 text-[11px] font-medium text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                            项目已封存
                          </span>
                        )}
                        {m.status !== "active" && (
                          <span className="rounded bg-slate-200 px-1.5 py-0.5 text-[11px] text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                            {STATUS_LABELS[m.status] || m.status}
                            {m.superseded_by ? ` → ${m.superseded_by}` : ""}
                          </span>
                        )}
                        {enrichingIds.includes(m.note_id) && (
                          <span className="inline-flex animate-pulse items-center gap-1 rounded bg-violet-100 px-1.5 py-0.5 text-[11px] font-medium text-violet-700 dark:bg-violet-950/60 dark:text-violet-300">
                            <Sparkles className="h-3 w-3" />
                            AI 补全中…
                          </span>
                        )}
                        <span
                          title={`创建：${formatShanghaiDateTime(m.created_at)}\n更新：${formatShanghaiDateTime(m.updated_at || m.created_at)}（上海时间）`}
                          className="font-mono text-[11px] text-[var(--ink-muted)]"
                        >
                          {sortBy === "created_desc" || sortBy === "created_asc"
                            ? `创建 ${formatShanghaiDateTime(m.created_at)}`
                            : formatShanghaiDateTime(m.updated_at || m.created_at)}
                        </span>
                      </div>

                      <div className="flex items-center gap-1">
                        {isGlobal && (
                          <button
                            type="button"
                            onClick={() =>
                              void api
                                .updateMemory({
                                  vault_id: targetId,
                                  note_id: m.note_id,
                                  pinned: !m.pinned,
                                })
                                .then(() => loadMemories())
                            }
                            className={`rounded-md border px-2 py-0.5 text-xs ${
                              m.pinned
                                ? "border-amber-300 bg-amber-50 text-amber-800 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-200"
                                : "border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                            }`}
                          >
                            {m.pinned ? "★ Core" : "☆ 置顶"}
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => startEdit(m)}
                          title="编辑"
                          className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-0.5 text-xs text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                        >
                          <Edit3 className="inline h-3 w-3" />
                        </button>
                        <button
                          type="button"
                          onClick={() =>
                            void api
                              .updateMemory({
                                vault_id: targetId,
                                note_id: m.note_id,
                                status: m.status === "archived" ? "active" : "archived",
                              })
                              .then(() => loadMemories())
                          }
                          className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-0.5 text-xs text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                        >
                          <Archive className="mr-1 inline h-3 w-3" />
                          {m.status === "archived" ? "恢复" : "归档"}
                        </button>
                        <button
                          type="button"
                          onClick={() =>
                            void api.deleteMemory(targetId, m.note_id).then(() => {
                              void loadMemories();
                              onRefresh();
                            })
                          }
                          className="rounded p-1 text-[var(--ink-muted)] hover:bg-rose-50 hover:text-rose-600 dark:hover:bg-rose-950/50 dark:hover:text-rose-400"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    </div>

                    <p className="mt-2 text-[13px] leading-relaxed text-[var(--ink-primary)]">
                      {m.text}
                    </p>
                    {m.why && (
                      <div className="mt-1 text-[11px] text-[var(--ink-muted)]">
                        原因：{m.why}
                      </div>
                    )}
                    {((m.triggers || []).length > 0 || (m.tags || []).length > 0) && (
                      <div className="mt-2 flex flex-wrap gap-1">
                        {(m.triggers || []).map((t) => (
                          <span
                            key={`trig-${t}`}
                            className="rounded-full bg-[var(--bg-muted)] px-2 py-0.5 text-[11px] text-[var(--ink-secondary)]"
                          >
                            #{t}
                          </span>
                        ))}
                        {(m.tags || []).map((tg) => (
                          <span
                            key={`tag-${tg}`}
                            className="rounded-full border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2 py-0.5 text-[11px] text-[var(--ink-muted)]"
                          >
                            tag:{tg}
                          </span>
                        ))}
                      </div>
                    )}
                    {(m.related_sources || []).length > 0 && (
                      <div className="mt-2 flex flex-wrap gap-1.5">
                        {(m.related_sources || []).map((s) => (
                          <span
                            key={s}
                            className="rounded border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2 py-0.5 font-mono text-xs text-[var(--ink-secondary)]"
                          >
                            {s}
                          </span>
                        ))}
                      </div>
                    )}
                    {evolutionList.length > 0 && (
                      <div className="mt-2 border-t border-[var(--border-subtle)] pt-2">
                        <button
                          type="button"
                          onClick={() =>
                            setExpandedEvolutionIds((prev) => ({
                              ...prev,
                              [m.note_id]: !prev[m.note_id],
                            }))
                          }
                          className="inline-flex items-center gap-1 text-[11px] font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                        >
                          {evoOpen ? (
                            <ChevronDown className="h-3 w-3" />
                          ) : (
                            <ChevronRight className="h-3 w-3" />
                          )}
                          <History className="h-3 w-3 text-[var(--ink-muted)]" />
                          演变记录（{evolutionList.length}）
                        </button>
                        {evoOpen && (
                          <ul className="mt-1.5 space-y-1 border-l-2 border-[var(--border-default)] pl-3 text-[11px] text-[var(--ink-secondary)]">
                            {evolutionList.map((entry, idx) => (
                              <li key={`${m.note_id}-evo-${idx}`} className="leading-relaxed">
                                {entry}
                              </li>
                            ))}
                          </ul>
                        )}
                      </div>
                    )}
                  </div>
                  );
                })}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};
