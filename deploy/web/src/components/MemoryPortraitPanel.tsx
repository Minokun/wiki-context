import React, { useMemo, useState } from "react";
import { ChevronDown, ChevronRight, RefreshCw, Sparkles, UserCheck, X } from "lucide-react";
import { api } from "../api/client";
import type { MemoryPortraitInfo, MemoryPortraitReport } from "../types";
import {
  countPortraitManifestEntries,
  stripHtmlCommentsForMarkdown,
} from "../utils/memoryHelpers";
import { formatShanghaiDateTime } from "../utils/time";
import { SafeMarkdownView } from "./SafeMarkdownView";

interface MemoryPortraitPanelProps {
  portrait: MemoryPortraitInfo | null;
  expanded: boolean;
  onToggleExpanded: () => void;
  llmReady: boolean;
  onOpenAgentConfig: () => void;
  onPortraitUpdated: (next: MemoryPortraitInfo) => void;
  onToast: (kind: "success" | "error" | "info", msg: string) => void;
}

type PortraitAction = "" | "incremental" | "force" | "no_llm";

export const MemoryPortraitPanel: React.FC<MemoryPortraitPanelProps> = ({
  portrait,
  expanded,
  onToggleExpanded,
  llmReady,
  onOpenAgentConfig,
  onPortraitUpdated,
  onToast,
}) => {
  const [busy, setBusy] = useState<PortraitAction>("");
  const [lastReport, setLastReport] = useState<MemoryPortraitReport | null>(null);

  const displayMarkdown = useMemo(
    () => stripHtmlCommentsForMarkdown(portrait?.content || ""),
    [portrait?.content],
  );
  const trackedCount = useMemo(
    () => countPortraitManifestEntries(portrait?.manifest),
    [portrait?.manifest],
  );

  const runAction = async (action: Exclude<PortraitAction, "">) => {
    if ((action === "incremental" || action === "force") && !llmReady) {
      onOpenAgentConfig();
      onToast("info", "请先配置整理大模型 API Key，或点击「无模型纯本地生成」");
      return;
    }
    setBusy(action);
    try {
      const payload =
        action === "incremental"
          ? { force: false }
          : action === "force"
            ? { force: true }
            : { no_llm: true };
      const report = await api.generateMemoryPortrait(payload);
      setLastReport(report);
      onPortraitUpdated({
        exists: Boolean(report.exists),
        path: report.path || portrait?.path || "",
        content: report.content ?? portrait?.content ?? "",
        summary: report.summary ?? portrait?.summary ?? "",
        updated_at: report.updated_at || portrait?.updated_at || "",
        manifest: report.manifest ?? portrait?.manifest ?? null,
      });
      if (!expanded) {
        onToggleExpanded();
      }
      if (report.cas_conflict) {
        onToast("info", "检测到记忆内容刚发生更新，请稍后再试一次");
      } else if (report.skipped) {
        onToast("info", "当前还没有已确认的长期记忆，暂未生成画像");
      } else if (report.noop && !report.wrote_portrait) {
        onToast("success", "画像已是最新，没有需要变动的内容");
      } else if (action === "no_llm") {
        onToast("success", "已按本地已确认记忆生成画像");
      } else if (action === "force") {
        onToast("success", "已强制重建用户画像");
      } else {
        onToast("success", "已完成画像增量更新");
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  const reportSummaryText = useMemo(() => {
    if (!lastReport) return "";
    if (lastReport.cas_conflict) {
      return "生成期间记忆发生并发更新，本次未覆盖原文件，可重试。";
    }
    if (lastReport.skipped) {
      return "当前尚无已确认的长期记忆，暂未写入画像文件。";
    }
    const parts: string[] = [];
    if (lastReport.wrote_portrait) {
      parts.push("已写入最新 PORTRAIT.md");
    } else if (lastReport.noop || lastReport.byte_identical) {
      parts.push("内容无变化");
    }
    if (typeof lastReport.confirmed_count === "number") {
      parts.push(`基于 ${lastReport.confirmed_count} 条已确认记忆`);
    }
    if (lastReport.deferred_ids && lastReport.deferred_ids.length > 0) {
      parts.push(`另有 ${lastReport.deferred_ids.length} 条待下轮增量更新`);
    }
    if (lastReport.unaddressed_ids && lastReport.unaddressed_ids.length > 0) {
      parts.push(`${lastReport.unaddressed_ids.length} 条未覆盖将在下次重试`);
    }
    return parts.join(" · ");
  }, [lastReport]);

  return (
    <div className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4 text-xs">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={onToggleExpanded}
              className="inline-flex items-center gap-1.5 font-semibold text-[var(--ink-primary)] hover:text-[var(--accent)]"
            >
              {expanded ? (
                <ChevronDown className="h-3.5 w-3.5" />
              ) : (
                <ChevronRight className="h-3.5 w-3.5" />
              )}
              <UserCheck className="h-3.5 w-3.5 text-[var(--accent)]" />
              <span>用户画像（PORTRAIT.md）</span>
            </button>
            <span
              className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                portrait?.exists
                  ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300"
                  : "bg-slate-200 text-slate-700 dark:bg-slate-800 dark:text-slate-300"
              }`}
            >
              {portrait?.exists ? "已生成" : "尚未生成"}
            </span>
            {portrait?.updated_at && (
              <span className="font-mono text-[11px] text-[var(--ink-muted)]">
                更新于 {formatShanghaiDateTime(portrait.updated_at)}
              </span>
            )}
            {trackedCount > 0 && (
              <span className="text-[11px] text-[var(--ink-muted)]">
                · 已跟踪 {trackedCount} 条已确认记忆
              </span>
            )}
          </div>
          <p className="text-[11px] text-[var(--ink-secondary)]">
            {portrait?.exists && portrait.summary
              ? portrait.summary
              : "根据已确认的偏好、规则与工作方式生成的独立只读画像，与 CORE.md 隔离维护，可增量刷新。"}
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            disabled={busy !== ""}
            onClick={() => void runAction("incremental")}
            className="inline-flex items-center gap-1 rounded-lg bg-[var(--accent)] px-2.5 py-1.5 text-[11px] font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-45"
          >
            <Sparkles className={`h-3 w-3 ${busy === "incremental" ? "animate-pulse" : ""}`} />
            {busy === "incremental" ? "更新中..." : "增量更新画像"}
          </button>
          <button
            type="button"
            disabled={busy !== ""}
            onClick={() => void runAction("force")}
            className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] disabled:opacity-45"
          >
            <RefreshCw className={`h-3 w-3 ${busy === "force" ? "animate-spin" : ""}`} />
            {busy === "force" ? "重建中..." : "强制重建"}
          </button>
          <button
            type="button"
            disabled={busy !== ""}
            onClick={() => void runAction("no_llm")}
            className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] disabled:opacity-45"
          >
            {busy === "no_llm" ? "生成中..." : "无模型纯本地生成"}
          </button>
        </div>
      </div>

      {reportSummaryText && (
        <div className="mt-2.5 flex items-start justify-between gap-2 rounded-lg border border-sky-200 bg-sky-50/70 px-3 py-2 text-[11px] text-sky-900 dark:border-sky-800 dark:bg-sky-950/30 dark:text-sky-200">
          <div className="space-y-1">
            <div>{reportSummaryText}</div>
            {lastReport?.warnings && lastReport.warnings.length > 0 && (
              <ul className="list-disc pl-4 text-[11px] text-amber-800 dark:text-amber-200">
                {lastReport.warnings.map((w, idx) => (
                  <li key={idx}>{w}</li>
                ))}
              </ul>
            )}
          </div>
          <button
            type="button"
            onClick={() => setLastReport(null)}
            className="text-sky-700/70 hover:text-sky-900 dark:text-sky-300/70"
            aria-label="关闭画像更新提示"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {expanded && (
        <div className="mt-3 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] p-4">
          {portrait?.exists && displayMarkdown ? (
            <SafeMarkdownView
              text={displayMarkdown}
              citations={[]}
              suppressCitations
              onClickCitation={() => {}}
            />
          ) : (
            <div className="py-4 text-center text-xs text-[var(--ink-muted)]">
              暂无画像内容，点击上方「增量更新画像」或「无模型纯本地生成」即可创建。
            </div>
          )}
          {portrait?.path && (
            <div className="mt-3 border-t border-[var(--border-subtle)] pt-2 font-mono text-[10.5px] text-[var(--ink-muted)]">
              文件路径：{portrait.path}
            </div>
          )}
        </div>
      )}
    </div>
  );
};
