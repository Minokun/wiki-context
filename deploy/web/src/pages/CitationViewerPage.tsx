import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertCircle,
  BookOpen,
  Check,
  ChevronLeft,
  ChevronRight,
  Copy,
  FileCode2,
  FileText,
  Loader2,
  RefreshCw,
  RotateCcw,
} from "lucide-react";
import { api } from "../api/client";
import { SafeMarkdownView } from "../components/SafeMarkdownView";
import { copyToClipboard } from "../platform/adapter";
import type { CitationReadResponse } from "../types";

interface InitialCitationParams {
  vaultId: string;
  vaultName: string;
  source: string;
  heading: string;
  lineStart: number | null;
  lineEnd: number | null;
  pageNum: number | null;
  citationNum: number | null;
  errata: string[];
}

function parseIntParam(raw: string | null): number | null {
  if (raw === null || raw.trim() === "") return null;
  const n = Number(raw);
  return Number.isInteger(n) ? n : null;
}

function parseInitialParams(): InitialCitationParams {
  const qs = new URLSearchParams(typeof window !== "undefined" ? window.location.search : "");
  let errata: string[] = [];
  const rawErrata = qs.get("errata");
  if (rawErrata) {
    try {
      const parsed = JSON.parse(rawErrata);
      if (Array.isArray(parsed)) {
        errata = parsed.map((x) => String(x || "").trim()).filter(Boolean);
      }
    } catch {
      errata = [];
    }
  }
  return {
    vaultId: (qs.get("vault_id") || "").trim(),
    vaultName: (qs.get("vault_name") || "").trim(),
    source: (qs.get("source") || "").trim(),
    heading: (qs.get("heading") || "").trim(),
    lineStart: parseIntParam(qs.get("line_start")),
    lineEnd: parseIntParam(qs.get("line_end")),
    pageNum: parseIntParam(qs.get("page_num")),
    citationNum: parseIntParam(qs.get("n")),
    errata,
  };
}

function splitFrontmatter(rawText: string): { frontmatter: string; body: string } {
  const normalized = rawText.replace(/\r\n?/g, "\n");
  const match = normalized.match(/^---\n([\s\S]*?)\n---\n?([\s\S]*)$/);
  if (!match) {
    return { frontmatter: "", body: normalized };
  }
  return { frontmatter: match[1].trim(), body: match[2].trimStart() };
}

export const CitationViewerPage: React.FC = () => {
  const initial = useMemo(() => parseInitialParams(), []);
  const [rangeStart, setRangeStart] = useState<number | null>(initial.lineStart);
  const [rangeEnd, setRangeEnd] = useState<number | null>(initial.lineEnd);
  const [pageNum, setPageNum] = useState<number | null>(initial.pageNum);
  const [viewMode, setViewMode] = useState<"rendered" | "raw">("rendered");
  const [loading, setLoading] = useState(true);
  const [resp, setResp] = useState<CitationReadResponse | null>(null);
  const [copied, setCopied] = useState(false);

  const loadContent = useCallback(
    async (opts: { startLine: number | null; endLine: number | null; page: number | null }) => {
      if (!initial.vaultId || !initial.source) {
        setResp({ status: "invalid", error: "缺少知识库 ID 或文档路径参数" });
        setLoading(false);
        return;
      }
      setLoading(true);
      try {
        const res = await api.readAssistantCitation({
          vault_id: initial.vaultId,
          source: initial.source,
          start_line: opts.page === null ? opts.startLine : null,
          end_line: opts.page === null ? opts.endLine : null,
          page_num: opts.page,
          mode: "lines",
        });
        setResp(res);
      } catch (e) {
        setResp({
          status: "offline",
          error: e instanceof Error ? e.message : String(e || "原文加载失败"),
        });
      } finally {
        setLoading(false);
      }
    },
    [initial.source, initial.vaultId],
  );

  useEffect(() => {
    void loadContent({ startLine: rangeStart, endLine: rangeEnd, page: pageNum });
  }, [loadContent, pageNum, rangeEnd, rangeStart]);

  useEffect(() => {
    const fileName = initial.source.split("/").pop() || initial.source || "原文查看";
    const prefix = initial.citationNum ? `[${initial.citationNum}] ` : "";
    document.title = `${prefix}${fileName} · 原文查看`;
  }, [initial.citationNum, initial.source]);

  const rawText = resp?.status === "ok" ? String(resp.content || resp.text || "") : "";
  const { frontmatter, body } = useMemo(() => splitFrontmatter(rawText), [rawText]);
  const rawLines = useMemo(() => (rawText ? rawText.replace(/\r\n?/g, "\n").split("\n") : []), [rawText]);
  const displayStartLine = resp?.start_line ?? rangeStart ?? 1;

  const mergedErrata = useMemo(() => {
    const seen = new Set<string>();
    const out: string[] = [];
    for (const txt of initial.errata) {
      if (txt && !seen.has(txt)) {
        seen.add(txt);
        out.push(txt);
      }
    }
    for (const pin of resp?.errata_pins || []) {
      const txt = String(pin?.text || "").trim();
      if (txt && !seen.has(txt)) {
        seen.add(txt);
        out.push(txt);
      }
    }
    return out;
  }, [initial.errata, resp?.errata_pins]);

  const locLabel = useMemo(() => {
    const activePage = resp?.page_num ?? pageNum;
    if (activePage !== null && activePage !== undefined) {
      return `第 ${Number(activePage) + 1} 页`;
    }
    const st = resp?.start_line ?? rangeStart;
    const en = resp?.end_line ?? rangeEnd;
    if (st !== null && st !== undefined) {
      return en !== null && en !== undefined ? `L${st}-${en}` : `L${st}+`;
    }
    return "全文片段";
  }, [pageNum, rangeEnd, rangeStart, resp?.end_line, resp?.page_num, resp?.start_line]);

  const handleCopy = () => {
    if (!rawText) return;
    void copyToClipboard(rawText).then((ok) => {
      if (ok) {
        setCopied(true);
        setTimeout(() => setCopied(false), 1500);
      }
    });
  };

  const expandUp = () => {
    const curStart = resp?.start_line ?? rangeStart ?? 1;
    const curEnd = resp?.end_line ?? rangeEnd ?? curStart + 80;
    setRangeStart(Math.max(1, curStart - 50));
    setRangeEnd(curEnd);
  };

  const expandDown = () => {
    const curStart = resp?.start_line ?? rangeStart ?? 1;
    const curEnd = resp?.end_line ?? rangeEnd ?? curStart + 80;
    setRangeStart(curStart);
    setRangeEnd(curEnd + 50);
  };

  const viewHead300 = () => {
    setPageNum(null);
    setRangeStart(1);
    setRangeEnd(300);
  };

  const resetToCitation = () => {
    setPageNum(initial.pageNum);
    setRangeStart(initial.lineStart);
    setRangeEnd(initial.lineEnd);
  };

  const isPaged = pageNum !== null || (resp?.page_num !== undefined && resp?.page_num !== null);
  const currentPage = Number(resp?.page_num ?? pageNum ?? 0);
  const isAtInitial =
    pageNum === initial.pageNum && rangeStart === initial.lineStart && rangeEnd === initial.lineEnd;

  return (
    <div className="flex h-screen flex-col bg-[var(--bg-canvas)] text-[var(--ink-primary)]">
      {/* Sticky Header */}
      <header className="shrink-0 border-b border-[var(--border-default)] bg-[var(--bg-surface)] px-5 py-3 shadow-2xs">
        <div className="mx-auto flex max-w-5xl flex-wrap items-start justify-between gap-3">
          <div className="min-w-0 flex-1 space-y-1">
            <div className="flex flex-wrap items-center gap-2 text-xs">
              {initial.citationNum !== null && (
                <span className="rounded bg-[var(--accent-soft)] px-1.5 py-0.5 font-mono text-[11px] font-bold text-[var(--accent)]">
                  [{initial.citationNum}]
                </span>
              )}
              <span className="inline-flex items-center gap-1 rounded-md border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2 py-0.5 text-[11px] font-medium text-[var(--ink-secondary)]">
                <BookOpen className="h-3 w-3 text-[var(--accent)]" />
                <span>{initial.vaultName || initial.vaultId}</span>
              </span>
              <span className="rounded-md bg-[var(--bg-muted)] px-2 py-0.5 font-mono text-[11px] font-semibold text-[var(--ink-primary)]">
                {locLabel}
              </span>
              {resp?.truncated && (
                <span className="rounded-md border border-amber-300 bg-amber-50 px-2 py-0.5 text-[10.5px] font-medium text-amber-800 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-200">
                  片段已截断，可继续向下展开
                </span>
              )}
            </div>
            <h1 className="truncate font-mono text-sm font-bold text-[var(--ink-primary)]" title={initial.source}>
              {initial.source || "未知文档"}
            </h1>
            {initial.heading && (
              <div className="truncate text-xs text-[var(--ink-secondary)]">章节：{initial.heading}</div>
            )}
          </div>

          <div className="flex shrink-0 flex-wrap items-center gap-1.5">
            <div className="inline-flex rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] p-0.5 text-xs">
              <button
                type="button"
                onClick={() => setViewMode("rendered")}
                className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-medium transition-colors ${
                  viewMode === "rendered"
                    ? "bg-[var(--bg-surface)] text-[var(--accent)] shadow-2xs"
                    : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                }`}
              >
                <FileText className="h-3.5 w-3.5" />
                <span>渲染视图</span>
              </button>
              <button
                type="button"
                onClick={() => setViewMode("raw")}
                className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-medium transition-colors ${
                  viewMode === "raw"
                    ? "bg-[var(--bg-surface)] text-[var(--accent)] shadow-2xs"
                    : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                }`}
              >
                <FileCode2 className="h-3.5 w-3.5" />
                <span>纯文本</span>
              </button>
            </div>

            <button
              type="button"
              disabled={!rawText}
              onClick={handleCopy}
              className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--ink-secondary)] hover:border-[var(--border-strong)] hover:text-[var(--ink-primary)] disabled:opacity-45"
            >
              {copied ? <Check className="h-3.5 w-3.5 text-emerald-500" /> : <Copy className="h-3.5 w-3.5" />}
              <span>{copied ? "已复制" : "复制原文"}</span>
            </button>

            <button
              type="button"
              disabled={loading}
              onClick={() => void loadContent({ startLine: rangeStart, endLine: rangeEnd, page: pageNum })}
              className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--ink-secondary)] hover:border-[var(--border-strong)] hover:text-[var(--ink-primary)] disabled:opacity-45"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
              <span>刷新</span>
            </button>
          </div>
        </div>

        {/* Navigation / Range Controls */}
        <div className="mx-auto mt-2.5 flex max-w-5xl flex-wrap items-center gap-2 border-t border-[var(--border-subtle)] pt-2 text-[11px]">
          {isPaged ? (
            <>
              <button
                type="button"
                disabled={loading || currentPage <= 0}
                onClick={() => setPageNum(Math.max(0, currentPage - 1))}
                className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2.5 py-1 font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] disabled:opacity-40"
              >
                <ChevronLeft className="h-3.5 w-3.5" />
                <span>上一页</span>
              </button>
              <button
                type="button"
                disabled={loading}
                onClick={() => setPageNum(currentPage + 1)}
                className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2.5 py-1 font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] disabled:opacity-40"
              >
                <span>下一页</span>
                <ChevronRight className="h-3.5 w-3.5" />
              </button>
            </>
          ) : (
            <>
              <button
                type="button"
                disabled={loading || (resp?.start_line ?? rangeStart ?? 1) <= 1}
                onClick={expandUp}
                className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2.5 py-1 font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] disabled:opacity-40"
              >
                向上扩展 50 行
              </button>
              <button
                type="button"
                disabled={loading}
                onClick={expandDown}
                className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2.5 py-1 font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] disabled:opacity-40"
              >
                向下扩展 50 行
              </button>
              <button
                type="button"
                disabled={loading}
                onClick={viewHead300}
                className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2.5 py-1 font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] disabled:opacity-40"
              >
                查看前 300 行
              </button>
            </>
          )}

          {!isAtInitial && (
            <button
              type="button"
              disabled={loading}
              onClick={resetToCitation}
              className="inline-flex items-center gap-1 rounded-lg border border-[var(--accent)]/40 bg-[var(--accent-soft)] px-2.5 py-1 font-medium text-[var(--accent)] hover:bg-[var(--accent)]/15 disabled:opacity-40"
            >
              <RotateCcw className="h-3 w-3" />
              <span>回到引用定位</span>
            </button>
          )}
        </div>
      </header>

      {/* Scrollable Document Body */}
      <main className="flex-1 overflow-y-auto px-5 py-4">
        <div className="mx-auto max-w-5xl space-y-3">
          {mergedErrata.length > 0 && (
            <div className="space-y-1 rounded-xl border border-amber-200 bg-amber-50/80 p-3 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950/35 dark:text-amber-200">
              <div className="font-semibold">人工勘误批注</div>
              {mergedErrata.map((ep, idx) => (
                <div key={`ep-${idx}`} className="leading-relaxed">
                  📌 {ep}
                </div>
              ))}
            </div>
          )}

          {loading ? (
            <div className="flex items-center justify-center gap-2 rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] py-16 text-xs text-[var(--ink-muted)]">
              <Loader2 className="h-4 w-4 animate-spin text-[var(--accent)]" />
              <span>正在读取原文片段...</span>
            </div>
          ) : resp?.status !== "ok" ? (
            <div className="space-y-2 rounded-2xl border border-rose-200 bg-rose-50/80 p-5 text-xs text-rose-800 dark:border-rose-800 dark:bg-rose-950/35 dark:text-rose-200">
              <div className="flex items-center gap-2 font-semibold">
                <AlertCircle className="h-4 w-4" />
                <span>无法读取原文</span>
              </div>
              <p className="leading-relaxed">{resp?.error || "当前权限或网络状态不允许重读原文"}</p>
            </div>
          ) : viewMode === "rendered" ? (
            <div className="rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-5 shadow-2xs">
              {frontmatter && (
                <details className="mb-3 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-3 py-2 text-[11px] text-[var(--ink-secondary)]">
                  <summary className="cursor-pointer font-medium text-[var(--ink-muted)] hover:text-[var(--ink-primary)]">
                    文档元信息（Frontmatter）
                  </summary>
                  <pre className="mt-2 overflow-x-auto whitespace-pre-wrap font-mono text-[11px] leading-relaxed text-[var(--ink-secondary)]">
                    {frontmatter}
                  </pre>
                </details>
              )}
              {body.trim() ? (
                <SafeMarkdownView
                  text={body}
                  citations={[]}
                  suppressCitations
                  onClickCitation={() => {}}
                />
              ) : (
                <div className="py-6 text-center text-xs text-[var(--ink-muted)]">（当前范围为空白内容）</div>
              )}
            </div>
          ) : (
            <div className="overflow-x-auto rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-4 shadow-2xs">
              <div className="space-y-0.5 font-mono text-[12px] leading-relaxed">
                {rawLines.map((ln, idx) => (
                  <div key={`raw-${idx}`} className="flex gap-3 hover:bg-[var(--bg-subtle)]/70">
                    <span className="w-12 shrink-0 select-none text-right text-[11px] text-[var(--ink-muted)]">
                      {displayStartLine + idx}
                    </span>
                    <span className="min-w-0 flex-1 whitespace-pre-wrap break-words text-[var(--ink-primary)]">
                      {ln || " "}
                    </span>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      </main>
    </div>
  );
};
