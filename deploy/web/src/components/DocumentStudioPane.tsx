import React, { Suspense, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  BookmarkPlus,
  Check,
  ChevronLeft,
  ChevronRight,
  Download,
  FileSpreadsheet,
  FileText,
  GitCompare,
  History,
  ListTree,
  Loader2,
  Plus,
  Presentation,
  RefreshCw,
  RotateCcw,
  Sparkles,
  Trash2,
  X,
  ZoomIn,
  ZoomOut,
} from "lucide-react";
import { api } from "../api/client";
import { saveExportedFile, type ExportArtifactFormat } from "../platform/adapter";
import type {
  AgentCitation,
  OfficeInspectResult,
  OfficePreviewResponse,
  WorkspaceArtifactInfo,
  WorkspaceBlock,
  WorkspaceState,
} from "../types";
import {
  blocksToMarkdown,
  extractTocFromBlocks,
  formatBlockDiffText,
  markdownToBlocks,
  normalizeSnapshots,
  type StudioMachineState,
  type StudioTab,
} from "../utils/documentStudio";
import { SafeMarkdownView } from "./SafeMarkdownView";

const LazyDataTableBlock = React.lazy(() => import("./renderers/LazyDataTableBlock"));

export interface LocalVaultOption {
  id: string;
  name: string;
}

interface DocumentStudioPaneProps {
  workspace: WorkspaceState | null;
  convId?: string;
  ephemeralWsId?: string;
  studioState: StudioMachineState;
  loading: boolean;
  saving: boolean;
  streaming: boolean;
  conflict: { latestRev?: number; message: string } | null;
  citations: AgentCitation[];
  localVaults: LocalVaultOption[];
  onClose: () => void;
  onSetTab: (tab: StudioTab) => void;
  onRefreshWorkspace: () => Promise<unknown>;
  onSaveBlocks: (blocks: WorkspaceBlock[], title?: string) => Promise<boolean>;
  onApplyDiffHunk: (hunkId: string, action: "accept" | "reject") => Promise<void>;
  onRollbackRev: (targetRev: number) => Promise<void>;
  onStartSelectionRewrite: (blockId: string, quote: string) => void;
  onCancelSelectionRewrite: () => void;
  onSubmitSelectionRewrite: (instruction: string) => Promise<void>;
  onSaveToWiki: (payload: {
    vault_id: string;
    relative_path?: string;
    title?: string;
    artifact_id?: string;
    artifact_ext?: string;
    overwrite?: boolean;
  }) => Promise<boolean>;
  onClickCitation: (cit: AgentCitation) => void;
  onToast: (kind: "success" | "error" | "info", msg: string) => void;
}

export const OfficeInspectStructuredView: React.FC<{
  inspect: OfficeInspectResult;
  degradedReason?: string;
  degradedMessage?: string;
}> = ({ inspect, degradedReason, degradedMessage }) => {
  const [activeSheetIdx, setActiveSheetIdx] = useState(0);
  const fmt = String(inspect.format || "").toLowerCase();

  useEffect(() => {
    setActiveSheetIdx(0);
  }, [inspect]);

  return (
    <div className="space-y-3 text-xs">
      {(degradedMessage || degradedReason) && (
        <div className="flex items-start gap-2 rounded-xl border border-amber-300/80 bg-amber-50/80 px-3 py-2 text-[11px] text-amber-900 dark:border-amber-700/70 dark:bg-amber-950/35 dark:text-amber-200">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <div>
            <div className="font-semibold">已降级为结构化 Office 预览</div>
            <div className="opacity-90">
              {degradedMessage || `原因：${degradedReason}（安装 LibreOffice soffice 后可开启高保真分页图预览）`}
            </div>
          </div>
        </div>
      )}

      {fmt === "xlsx" && Array.isArray(inspect.sheets) && inspect.sheets.length > 0 && (
        <div className="space-y-2.5">
          <div className="flex flex-wrap items-center gap-1.5">
            {inspect.sheets.map((sh, idx) => (
              <button
                key={`${sh.name}-${idx}`}
                type="button"
                onClick={() => setActiveSheetIdx(idx)}
                className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-[11px] font-semibold transition-colors ${
                  idx === activeSheetIdx
                    ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                    : "border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                }`}
              >
                <FileSpreadsheet className="h-3 w-3" />
                <span>{sh.name}</span>
                <span className="font-mono text-[10px] opacity-75">({sh.row_count})</span>
              </button>
            ))}
          </div>
          {(() => {
            const sheet = inspect.sheets[activeSheetIdx] || inspect.sheets[0];
            if (!sheet) return null;
            const headers =
              sheet.headers.length > 0
                ? sheet.headers
                : sheet.rows[0]?.map((_, cIdx) => `列 ${cIdx + 1}`) || ["空表"];
            return (
              <div className="space-y-2">
                <div className="flex flex-wrap items-center gap-2 text-[11px] text-[var(--ink-muted)]">
                  <span>工作表：{sheet.name}</span>
                  {sheet.has_formulas && (
                    <span className="rounded bg-indigo-500/12 px-1.5 py-0.5 font-mono text-[10px] text-indigo-700 dark:text-indigo-300">
                      含 {sheet.formulas?.length || 0} 个公式
                    </span>
                  )}
                  {sheet.merges && sheet.merges.length > 0 && (
                    <span className="rounded bg-[var(--bg-muted)] px-1.5 py-0.5 font-mono text-[10px]">
                      合并区域 {sheet.merges.length} 处
                    </span>
                  )}
                  {sheet.truncated && (
                    <span className="text-amber-700 dark:text-amber-300">
                      仅预览前 {sheet.rows.length} / {sheet.row_count} 行
                    </span>
                  )}
                </div>
                <Suspense
                  fallback={
                    <div className="rounded-xl border border-[var(--border-default)] p-4 text-center text-[11px] text-[var(--ink-muted)]">
                      正在加载表格视图...
                    </div>
                  }
                >
                  <LazyDataTableBlock
                    title={sheet.name}
                    headers={headers}
                    rows={sheet.rows}
                  />
                </Suspense>
              </div>
            );
          })()}
        </div>
      )}

      {fmt === "docx" && (
        <div className="space-y-3">
          {Array.isArray(inspect.outline) && inspect.outline.length > 0 && (
            <div className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-3">
              <div className="mb-1.5 font-bold text-[var(--ink-primary)]">文档大纲</div>
              <div className="space-y-1">
                {inspect.outline.map((item, idx) => (
                  <div
                    key={`doc-ol-${idx}`}
                    style={{ paddingLeft: `${Math.max(0, item.level - 1) * 12}px` }}
                    className="truncate text-[11px] text-[var(--ink-secondary)]"
                  >
                    <span className="mr-1.5 font-mono text-[10px] text-[var(--ink-muted)]">H{item.level}</span>
                    {item.text}
                  </div>
                ))}
              </div>
            </div>
          )}
          <div className="space-y-2 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-3.5">
            {(inspect.paragraphs || []).map((p, idx) => {
              if (!p.text.trim()) return null;
              return (
                <div
                  key={`doc-p-${p.para_idx ?? idx}`}
                  className={
                    p.is_heading
                      ? "pt-1.5 font-bold text-[var(--ink-primary)]"
                      : "leading-relaxed text-[var(--ink-secondary)]"
                  }
                >
                  {p.text}
                </div>
              );
            })}
            {Array.isArray(inspect.tables) &&
              inspect.tables.map((tbl, tIdx) => {
                if (!tbl.rows || tbl.rows.length === 0) return null;
                const headers = tbl.rows[0] || [];
                const rows = tbl.rows.slice(1);
                return (
                  <div key={`doc-tbl-${tbl.table_idx ?? tIdx}`} className="pt-2">
                    <Suspense
                      fallback={
                        <div className="rounded-lg border p-2 text-[11px] text-[var(--ink-muted)]">
                          加载表格...
                        </div>
                      }
                    >
                      <LazyDataTableBlock
                        title={`表格 ${tIdx + 1}`}
                        headers={headers}
                        rows={rows}
                      />
                    </Suspense>
                  </div>
                );
              })}
          </div>
        </div>
      )}

      {fmt === "pptx" && Array.isArray(inspect.slides) && (
        <div className="space-y-2.5">
          {inspect.slides.map((sl) => (
            <div
              key={`slide-${sl.slide_idx}`}
              className="space-y-2 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-3.5 shadow-2xs"
            >
              <div className="flex items-center justify-between border-b border-[var(--border-subtle)] pb-1.5">
                <div className="flex items-center gap-1.5 font-bold text-[var(--ink-primary)]">
                  <Presentation className="h-3.5 w-3.5 text-[var(--accent)]" />
                  <span>
                    第 {sl.slide_number} 页{sl.title ? ` · ${sl.title}` : ""}
                  </span>
                </div>
              </div>
              <div className="space-y-1.5">
                {sl.text_boxes
                  .filter((tb) => !tb.is_title || tb.paragraphs.length > 1)
                  .map((tb) => (
                    <div key={`tb-${tb.shape_idx}`} className="space-y-0.5 text-[11.5px] text-[var(--ink-secondary)]">
                      {tb.paragraphs.map((p, pIdx) => (
                        <div key={`sl-p-${p.para_idx ?? pIdx}`} className="leading-relaxed">
                          • {p.text}
                        </div>
                      ))}
                    </div>
                  ))}
              </div>
              {Array.isArray(sl.tables) &&
                sl.tables.map((tbl, tIdx) => {
                  if (!tbl.length) return null;
                  return (
                    <Suspense
                      key={`sl-tbl-${tIdx}`}
                      fallback={<div className="text-[11px] text-[var(--ink-muted)]">加载表格...</div>}
                    >
                      <LazyDataTableBlock headers={tbl[0]} rows={tbl.slice(1)} />
                    </Suspense>
                  );
                })}
              {sl.notes && (
                <div className="rounded-lg bg-[var(--bg-subtle)] px-2.5 py-1.5 text-[11px] text-[var(--ink-muted)]">
                  备注：{sl.notes}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
};

export const DocumentStudioPane: React.FC<DocumentStudioPaneProps> = ({
  workspace,
  convId,
  ephemeralWsId,
  studioState,
  loading,
  saving,
  streaming,
  conflict,
  citations,
  localVaults,
  onClose,
  onSetTab,
  onRefreshWorkspace,
  onSaveBlocks,
  onApplyDiffHunk,
  onRollbackRev,
  onStartSelectionRewrite,
  onCancelSelectionRewrite,
  onSubmitSelectionRewrite,
  onSaveToWiki,
  onClickCitation,
  onToast,
}) => {
  const blocks = useMemo(() => workspace?.blocks || [], [workspace?.blocks]);
  const pendingHunks = useMemo(() => workspace?.pending_hunks || [], [workspace?.pending_hunks]);
  const artifacts = useMemo(() => workspace?.artifacts || [], [workspace?.artifacts]);
  const snapshots = useMemo(() => normalizeSnapshots(workspace?.snapshots), [workspace?.snapshots]);
  const tocItems = useMemo(() => extractTocFromBlocks(blocks), [blocks]);

  const [tocOpen, setTocOpen] = useState(false);
  const [editMode, setEditMode] = useState<"markdown" | "blocks">("markdown");
  const [draftTitle, setDraftTitle] = useState("");
  const [draftMarkdown, setDraftMarkdown] = useState("");
  const [draftBlocks, setDraftBlocks] = useState<WorkspaceBlock[]>([]);
  const [rewriteInstruction, setRewriteInstruction] = useState("");
  const [exportingFmt, setExportingFmt] = useState<ExportArtifactFormat | "">("");

  // Save to Wiki inline modal state
  const [saveWikiOpen, setSaveWikiOpen] = useState(false);
  const [wikiVaultId, setWikiVaultId] = useState("");
  const [wikiRelPath, setWikiRelPath] = useState("");

  // Office preview state
  const [selectedAid, setSelectedAid] = useState("");
  const [officePreview, setOfficePreview] = useState<OfficePreviewResponse | null>(null);
  const [officeLoading, setOfficeLoading] = useState(false);
  const [officeError, setOfficeError] = useState("");
  const [previewBlobUrls, setPreviewBlobUrls] = useState<string[]>([]);
  const [previewPageIdx, setPreviewPageIdx] = useState(0);
  const [previewZoom, setPreviewZoom] = useState(100);

  const previewContainerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    setDraftTitle(workspace?.title || "");
    setDraftMarkdown(blocksToMarkdown(blocks));
    setDraftBlocks(blocks);
  }, [workspace?.rev, workspace?.title, blocks]);

  useEffect(() => {
    if (localVaults.length > 0 && (!wikiVaultId || !localVaults.some((v) => v.id === wikiVaultId))) {
      setWikiVaultId(localVaults[0].id);
    }
  }, [localVaults, wikiVaultId]);

  useEffect(() => {
    if (artifacts.length === 0) {
      setSelectedAid("");
      return;
    }
    if (!selectedAid || !artifacts.some((a) => a.aid === selectedAid)) {
      setSelectedAid(artifacts[artifacts.length - 1].aid);
    }
  }, [artifacts, selectedAid]);

  const activeArtifact: WorkspaceArtifactInfo | undefined = useMemo(
    () => artifacts.find((a) => a.aid === selectedAid) || artifacts[artifacts.length - 1],
    [artifacts, selectedAid],
  );

  const loadOfficePreview = async (aidOverride?: string) => {
    const aid = aidOverride || activeArtifact?.aid;
    if (!aid) return;
    setOfficeLoading(true);
    setOfficeError("");
    try {
      const res = await api.previewOfficeArtifact({
        conv_id: convId || undefined,
        ephemeral_ws_id: ephemeralWsId || undefined,
        ws_id: workspace?.ws_id || undefined,
        artifact_id: aid,
        aid,
      });
      setOfficePreview(res);
      setPreviewPageIdx(0);
    } catch (err) {
      setOfficeError(err instanceof Error ? err.message : String(err));
    } finally {
      setOfficeLoading(false);
    }
  };

  useEffect(() => {
    if (studioState.activeTab === "office" && activeArtifact?.aid) {
      void loadOfficePreview(activeArtifact.aid);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [studioState.activeTab, activeArtifact?.aid, workspace?.rev]);

  // Fetch PNG preview URLs via authenticated fetch -> blob: URL
  const previewUrlsKey = (officePreview?.preview_urls || []).join("\n");
  useEffect(() => {
    const urls = officePreview?.preview_urls || [];
    if (urls.length === 0) {
      setPreviewBlobUrls([]);
      return;
    }
    const ctrl = new AbortController();
    let active = true;
    const created: string[] = [];

    void Promise.all(
      urls.map(async (u) => {
        try {
          const blobUrl = await api.fetchWorkspacePreviewBlobUrl(u, ctrl.signal);
          created.push(blobUrl);
          return blobUrl;
        } catch {
          return "";
        }
      }),
    ).then((resolved) => {
      if (!active) {
        for (const b of created) URL.revokeObjectURL(b);
        return;
      }
      setPreviewBlobUrls(resolved.filter(Boolean));
    });

    return () => {
      active = false;
      ctrl.abort();
      for (const b of created) URL.revokeObjectURL(b);
    };
  }, [previewUrlsKey, officePreview?.preview_urls]);

  const handleMouseUpPreview = () => {
    if (streaming || studioState.activeTab !== "preview") return;
    const sel = typeof window !== "undefined" ? window.getSelection() : null;
    if (!sel || sel.isCollapsed) return;
    const text = sel.toString().trim();
    if (text.length < 2) return;
    const anchorNode = sel.anchorNode;
    const el =
      anchorNode instanceof HTMLElement
        ? anchorNode
        : anchorNode?.parentElement || null;
    const blockEl = el?.closest("[data-block-id]") as HTMLElement | null;
    const blockId = blockEl?.dataset.blockId || blocks[0]?.block_id || "doc";
    setRewriteInstruction("");
    onStartSelectionRewrite(blockId, text);
  };

  const handleSaveEdit = async () => {
    const nextBlocks =
      editMode === "markdown"
        ? markdownToBlocks(draftMarkdown, blocks)
        : draftBlocks;
    const ok = await onSaveBlocks(nextBlocks, draftTitle.trim() || undefined);
    if (ok) {
      onSetTab("preview");
    }
  };

  const handleExport = async (format: ExportArtifactFormat) => {
    if (exportingFmt) return;
    setExportingFmt(format);
    try {
      const md = blocksToMarkdown(blocks);
      const { blob, filename } = await api.exportAssistantArtifact({
        conv_id: convId || undefined,
        ephemeral_ws_id: ephemeralWsId || undefined,
        ws_id: workspace?.ws_id || undefined,
        artifact_id: activeArtifact?.aid,
        aid: activeArtifact?.aid,
        title: workspace?.title || draftTitle || "工作台文档",
        markdown: md,
        blocks,
        citations,
        format,
      });
      const saved = await saveExportedFile(blob, filename, format);
      if (saved.saved) {
        const displayName = saved.path ? saved.path.split(/[/\\]/).pop() || filename : filename;
        onToast("success", `已导出 ${displayName}`);
      }
    } catch (err) {
      onToast("error", err instanceof Error ? err.message : String(err));
    } finally {
      setExportingFmt("");
    }
  };

  const scrollToTocItem = (blockId: string, anchorId: string) => {
    const byBlock = document.getElementById(`studio-blk-${blockId}`);
    if (byBlock) {
      byBlock.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }
    const byAnchor = document.getElementById(anchorId);
    byAnchor?.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  const tabs: { id: StudioTab; label: string; badge?: number }[] = [
    { id: "preview", label: "实时预览" },
    { id: "edit", label: "编辑" },
    { id: "diff", label: "Diff 审查", badge: pendingHunks.length },
    { id: "office", label: "Office 产物", badge: artifacts.length },
  ];

  return (
    <div className="flex h-full min-h-0 flex-col bg-[var(--bg-surface)] text-[var(--ink-primary)]">
      {/* Studio Top Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-default)] bg-[var(--bg-subtle)] px-3 py-2">
        <div className="flex min-w-0 items-center gap-1.5">
          <FileText className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />
          <span className="truncate text-xs font-bold">
            {workspace?.title || "活文档工作台"}
          </span>
          <span className="shrink-0 rounded bg-[var(--bg-muted)] px-1.5 py-0.5 font-mono text-[10px] font-semibold text-[var(--ink-secondary)]">
            rev {workspace?.rev ?? 0}
          </span>
          {workspace?.ephemeral && (
            <span className="shrink-0 rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-amber-700 dark:text-amber-300">
              无痕沙盒
            </span>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-1">
          {snapshots.length > 0 && (
            <label className="inline-flex items-center gap-1 text-[10.5px] text-[var(--ink-muted)]" title="版本回退">
              <History className="h-3 w-3" />
              <select
                aria-label="选择历史版本回退"
                disabled={saving}
                value={workspace?.rev ?? 0}
                onChange={(e) => {
                  const target = Number(e.target.value);
                  if (Number.isInteger(target) && target !== (workspace?.rev ?? 0)) {
                    void onRollbackRev(target);
                  }
                }}
                className="rounded border border-[var(--border-default)] bg-[var(--bg-surface)] px-1.5 py-0.5 font-mono text-[10.5px] text-[var(--ink-primary)]"
              >
                {snapshots.map((s) => (
                  <option key={s.rev} value={s.rev}>
                    rev {s.rev}{s.rev === workspace?.rev ? " (当前)" : ""}
                  </option>
                ))}
              </select>
            </label>
          )}

          {tocItems.length > 0 && studioState.activeTab === "preview" && (
            <button
              type="button"
              onClick={() => setTocOpen((v) => !v)}
              title="切换目录大纲"
              className={`inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-[10.5px] font-medium ${
                tocOpen
                  ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                  : "border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-secondary)]"
              }`}
            >
              <ListTree className="h-3 w-3" />
              <span>大纲</span>
            </button>
          )}

          <button
            type="button"
            onClick={() => {
              setWikiRelPath("");
              setSaveWikiOpen((v) => !v);
            }}
            disabled={!workspace || localVaults.length === 0}
            title={localVaults.length === 0 ? "需有本地知识库才能保存" : "保存到本地知识库"}
            className="inline-flex items-center gap-1 rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-1.5 py-0.5 text-[10.5px] font-medium text-[var(--ink-secondary)] hover:border-[var(--accent)] hover:text-[var(--accent)] disabled:opacity-45"
          >
            <BookmarkPlus className="h-3 w-3" />
            <span>存库</span>
          </button>

          <button
            type="button"
            onClick={onClose}
            aria-label="收起工作台"
            title="收起活文档工作台"
            className="rounded-md p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      {/* Mode Sub-tabs + Export Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-1.5 text-[11px]">
        <div className="inline-flex items-center rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] p-0.5">
          {tabs.map((t) => {
            const active = studioState.activeTab === t.id;
            return (
              <button
                key={t.id}
                type="button"
                onClick={() => onSetTab(t.id)}
                className={`inline-flex items-center gap-1 rounded-md px-2 py-0.5 font-medium transition-colors ${
                  active
                    ? "bg-[var(--bg-surface)] text-[var(--accent)] shadow-2xs"
                    : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                }`}
              >
                <span>{t.label}</span>
                {typeof t.badge === "number" && t.badge > 0 && (
                  <span className="rounded-full bg-[var(--accent-soft)] px-1.5 py-0 font-mono text-[10px] font-bold text-[var(--accent)]">
                    {t.badge}
                  </span>
                )}
              </button>
            );
          })}
        </div>

        <div className="flex items-center gap-1">
          {(["md", "docx", "xlsx", "pptx"] as ExportArtifactFormat[]).map((fmt) => (
            <button
              key={fmt}
              type="button"
              disabled={Boolean(exportingFmt) || (blocks.length === 0 && artifacts.length === 0)}
              onClick={() => void handleExport(fmt)}
              title={`导出 .${fmt}`}
              className="inline-flex items-center gap-0.5 rounded border border-[var(--border-default)] bg-[var(--bg-subtle)] px-1.5 py-0.5 font-mono text-[10px] font-semibold uppercase text-[var(--ink-secondary)] hover:border-[var(--accent)] hover:text-[var(--accent)] disabled:opacity-45"
            >
              {exportingFmt === fmt ? (
                <Loader2 className="h-2.5 w-2.5 animate-spin" />
              ) : (
                <Download className="h-2.5 w-2.5" />
              )}
              <span>{fmt}</span>
            </button>
          ))}
        </div>
      </div>

      {/* Conflict Alert (409 CAS) */}
      {conflict && (
        <div className="flex items-center justify-between gap-2 border-b border-rose-200 bg-rose-50/90 px-3 py-2 text-[11px] text-rose-800 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-200">
          <span className="min-w-0 flex-1">
            {conflict.message}
            {conflict.latestRev !== undefined ? `（最新 rev=${conflict.latestRev}）` : ""}
          </span>
          <button
            type="button"
            onClick={() => void onRefreshWorkspace()}
            className="inline-flex shrink-0 items-center gap-1 rounded-md border border-rose-300 bg-white px-2 py-0.5 font-semibold text-rose-700 hover:bg-rose-50 dark:border-rose-700 dark:bg-rose-950 dark:text-rose-200"
          >
            <RotateCcw className="h-3 w-3" />
            刷新最新修订
          </button>
        </div>
      )}

      {/* Save to Wiki Popover Card */}
      {saveWikiOpen && (
        <div className="space-y-2 border-b border-[var(--border-default)] bg-[var(--bg-subtle)] px-3 py-2.5 text-xs">
          <div className="flex items-center justify-between">
            <span className="font-bold text-[var(--ink-primary)]">保存到本地知识库</span>
            <button
              type="button"
              onClick={() => setSaveWikiOpen(false)}
              className="text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <select
              value={wikiVaultId}
              onChange={(e) => setWikiVaultId(e.target.value)}
              className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-1 text-xs"
            >
              {localVaults.map((v) => (
                <option key={v.id} value={v.id}>
                  {v.name}
                </option>
              ))}
            </select>
            <input
              type="text"
              value={wikiRelPath}
              onChange={(e) => setWikiRelPath(e.target.value)}
              placeholder="可选相对路径（留空自动命名）"
              className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-1 text-xs"
            />
          </div>
          <div className="flex items-center justify-end gap-2">
            <button
              type="button"
              onClick={() => setSaveWikiOpen(false)}
              className="rounded-md px-2 py-1 text-[11px] text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
            >
              取消
            </button>
            <button
              type="button"
              disabled={saving || !wikiVaultId}
              onClick={() => {
                void onSaveToWiki({
                  vault_id: wikiVaultId,
                  relative_path: wikiRelPath.trim() || undefined,
                  title: workspace?.title,
                  artifact_id: studioState.activeTab === "office" ? activeArtifact?.aid : undefined,
                  artifact_ext: studioState.activeTab === "office" ? activeArtifact?.ext : undefined,
                }).then((ok) => {
                  if (ok) setSaveWikiOpen(false);
                });
              }}
              className="inline-flex items-center gap-1 rounded-md bg-[var(--accent)] px-2.5 py-1 text-[11px] font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
            >
              <Check className="h-3 w-3" />
              确认保存
            </button>
          </div>
        </div>
      )}

      {/* Selection Rewrite Floating Prompt */}
      {studioState.mode === "SELECTION_REWRITE" && studioState.selection && (
        <div className="space-y-2 border-b border-indigo-200 bg-indigo-50/70 px-3 py-2.5 text-xs dark:border-indigo-800/70 dark:bg-indigo-950/35">
          <div className="flex items-center justify-between gap-2">
            <span className="inline-flex items-center gap-1 font-bold text-indigo-800 dark:text-indigo-200">
              <Sparkles className="h-3.5 w-3.5" />
              划词局部改写（{studioState.selection.blockId}）
            </span>
            <button
              type="button"
              onClick={onCancelSelectionRewrite}
              className="text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
          <div className="line-clamp-2 rounded-lg border border-indigo-200/80 bg-[var(--bg-surface)] px-2.5 py-1.5 text-[11px] text-[var(--ink-secondary)] dark:border-indigo-800">
            “{studioState.selection.quote}”
          </div>
          <form
            className="flex items-center gap-1.5"
            onSubmit={(e) => {
              e.preventDefault();
              if (!rewriteInstruction.trim() || streaming) return;
              void onSubmitSelectionRewrite(rewriteInstruction);
            }}
          >
            <input
              type="text"
              autoFocus
              value={rewriteInstruction}
              onChange={(e) => setRewriteInstruction(e.target.value)}
              placeholder="输入改写指令（如：精简为要点、补充依据或公式）..."
              className="min-w-0 flex-1 rounded-lg border border-indigo-300 bg-[var(--bg-surface)] px-2.5 py-1 text-xs focus:border-[var(--accent)] focus:outline-none dark:border-indigo-700"
            />
            <button
              type="submit"
              disabled={streaming || !rewriteInstruction.trim()}
              className="shrink-0 rounded-lg bg-indigo-600 px-3 py-1 text-[11px] font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
            >
              发送改写
            </button>
          </form>
        </div>
      )}

      {/* Main Content Area */}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        {/* Optional TOC Sidebar */}
        {tocOpen && tocItems.length > 0 && studioState.activeTab === "preview" && (
          <nav
            aria-label="文档目录大纲"
            className="w-44 shrink-0 space-y-1 overflow-y-auto border-r border-[var(--border-subtle)] bg-[var(--bg-subtle)]/50 p-2.5 text-[11px]"
          >
            <div className="px-1 pb-1 font-bold text-[var(--ink-muted)]">目录导航</div>
            {tocItems.map((item, idx) => (
              <button
                key={`${item.blockId}-${idx}`}
                type="button"
                onClick={() => scrollToTocItem(item.blockId, item.anchorId)}
                style={{ paddingLeft: `${Math.max(4, (item.level - 1) * 10 + 4)}px` }}
                className="block w-full truncate rounded px-1.5 py-1 text-left text-[var(--ink-secondary)] hover:bg-[var(--bg-surface)] hover:text-[var(--accent)]"
                title={item.text}
              >
                {item.text}
              </button>
            ))}
          </nav>
        )}

        <div ref={previewContainerRef} className="min-w-0 flex-1 overflow-y-auto p-3.5">
          {loading ? (
            <div className="flex items-center justify-center gap-2 py-16 text-xs text-[var(--ink-muted)]">
              <Loader2 className="h-4 w-4 animate-spin text-[var(--accent)]" />
              <span>正在同步工作区文档...</span>
            </div>
          ) : studioState.activeTab === "preview" ? (
            blocks.length === 0 ? (
              <div className="rounded-xl border border-dashed border-[var(--border-default)] p-6 text-center text-xs text-[var(--ink-muted)]">
                <p>当前工作台暂无文档内容。</p>
                <p className="mt-1">
                  可在回答底部点击「在工作台打开」导入长篇报告，或直接向 AI 下达“起草方案 / 生成 Excel / 生成 PPT”指令。
                </p>
              </div>
            ) : (
              <div className="space-y-2.5" onMouseUp={handleMouseUpPreview}>
                <div className="flex items-center justify-between text-[10.5px] text-[var(--ink-muted)]">
                  <span>提示：选中任意段落文字即可唤起「划词局部改写」</span>
                  {streaming && (
                    <span className="inline-flex items-center gap-1 text-[var(--accent)]">
                      <Loader2 className="h-3 w-3 animate-spin" />
                      AI 协作中...
                    </span>
                  )}
                </div>
                {blocks.map((blk) => {
                  const md = blocksToMarkdown([blk]);
                  if (!md.trim()) return null;
                  return (
                    <div
                      key={blk.block_id}
                      id={`studio-blk-${blk.block_id}`}
                      data-block-id={blk.block_id}
                      className="group relative rounded-lg px-1.5 py-0.5 transition-colors hover:bg-[var(--bg-subtle)]/50"
                    >
                      <SafeMarkdownView
                        text={md}
                        citations={citations}
                        onClickCitation={onClickCitation}
                      />
                    </div>
                  );
                })}
              </div>
            )
          ) : studioState.activeTab === "edit" ? (
            <div className="space-y-3 text-xs">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="inline-flex rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] p-0.5 text-[11px]">
                  <button
                    type="button"
                    onClick={() => {
                      if (editMode === "blocks") {
                        setDraftMarkdown(blocksToMarkdown(draftBlocks));
                      }
                      setEditMode("markdown");
                    }}
                    className={`rounded-md px-2 py-0.5 font-medium ${
                      editMode === "markdown"
                        ? "bg-[var(--bg-surface)] text-[var(--accent)] shadow-2xs"
                        : "text-[var(--ink-secondary)]"
                    }`}
                  >
                    Markdown 全文
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      if (editMode === "markdown") {
                        setDraftBlocks(markdownToBlocks(draftMarkdown, blocks));
                      }
                      setEditMode("blocks");
                    }}
                    className={`rounded-md px-2 py-0.5 font-medium ${
                      editMode === "blocks"
                        ? "bg-[var(--bg-surface)] text-[var(--accent)] shadow-2xs"
                        : "text-[var(--ink-secondary)]"
                    }`}
                  >
                    逐块编辑 ({draftBlocks.length})
                  </button>
                </div>

                <button
                  type="button"
                  disabled={saving}
                  onClick={() => void handleSaveEdit()}
                  className="inline-flex items-center gap-1 rounded-lg bg-[var(--accent)] px-3 py-1 text-[11px] font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                >
                  {saving ? <Loader2 className="h-3 w-3 animate-spin" /> : <Check className="h-3 w-3" />}
                  <span>保存修订 (rev {workspace?.rev ?? 0})</span>
                </button>
              </div>

              <label className="block space-y-1">
                <span className="text-[11px] font-semibold text-[var(--ink-secondary)]">文档标题</span>
                <input
                  type="text"
                  value={draftTitle}
                  onChange={(e) => setDraftTitle(e.target.value)}
                  className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs focus:border-[var(--accent)] focus:outline-none"
                />
              </label>

              {editMode === "markdown" ? (
                <textarea
                  value={draftMarkdown}
                  onChange={(e) => setDraftMarkdown(e.target.value)}
                  rows={18}
                  placeholder="在此编辑 Markdown 文档内容..."
                  className="w-full rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-3 font-mono text-[12px] leading-relaxed text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                />
              ) : (
                <div className="space-y-2.5">
                  {draftBlocks.map((blk, idx) => (
                    <div
                      key={blk.block_id}
                      className="space-y-1.5 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)]/60 p-2.5"
                    >
                      <div className="flex items-center justify-between gap-2 text-[10.5px]">
                        <div className="flex items-center gap-1.5">
                          <span className="rounded bg-[var(--bg-muted)] px-1.5 py-0.5 font-mono font-semibold text-[var(--ink-secondary)]">
                            {blk.type}
                          </span>
                          <span className="font-mono text-[var(--ink-muted)]">{blk.block_id}</span>
                        </div>
                        <button
                          type="button"
                          onClick={() =>
                            setDraftBlocks((prev) => prev.filter((_, i) => i !== idx))
                          }
                          title="删除该块"
                          className="rounded p-0.5 text-[var(--ink-muted)] hover:text-rose-600"
                        >
                          <Trash2 className="h-3 w-3" />
                        </button>
                      </div>
                      <textarea
                        rows={Math.min(8, Math.max(2, blk.text.split("\n").length))}
                        value={blk.text}
                        onChange={(e) => {
                          const val = e.target.value;
                          setDraftBlocks((prev) =>
                            prev.map((item, i) => (i === idx ? { ...item, text: val } : item)),
                          );
                        }}
                        className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-[11.5px] leading-relaxed focus:border-[var(--accent)] focus:outline-none"
                      />
                    </div>
                  ))}
                  <button
                    type="button"
                    onClick={() =>
                      setDraftBlocks((prev) => [
                        ...prev,
                        {
                          block_id: `blk_new_${Date.now()}`,
                          type: "paragraph",
                          text: "",
                        },
                      ])
                    }
                    className="inline-flex items-center gap-1 rounded-lg border border-dashed border-[var(--border-strong)] px-3 py-1.5 text-[11px] font-medium text-[var(--ink-secondary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                  >
                    <Plus className="h-3.5 w-3.5" />
                    添加段落块
                  </button>
                </div>
              )}
            </div>
          ) : studioState.activeTab === "diff" ? (
            <div className="space-y-3 text-xs">
              {pendingHunks.length === 0 ? (
                <div className="rounded-xl border border-dashed border-[var(--border-default)] p-6 text-center text-[var(--ink-muted)]">
                  当前没有待审查的块级 Diff 变更。使用「划词局部改写」或让 AI 执行 `doc_patch` 后将在此逐块展示红删绿增对比。
                </div>
              ) : (
                pendingHunks.map((hunk) => {
                  const beforeTxt = formatBlockDiffText(hunk.before);
                  const afterTxt = formatBlockDiffText(hunk.after);
                  return (
                    <div
                      key={hunk.hunk_id}
                      className="overflow-hidden rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)]"
                    >
                      <div className="flex items-center justify-between gap-2 border-b border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-3 py-1.5">
                        <div className="flex items-center gap-1.5 text-[11px]">
                          <GitCompare className="h-3.5 w-3.5 text-[var(--accent)]" />
                          <span className="font-mono font-semibold uppercase">{hunk.op}</span>
                          <span className="font-mono text-[var(--ink-muted)]">{hunk.block_id}</span>
                        </div>
                        <div className="flex items-center gap-1.5">
                          <button
                            type="button"
                            disabled={saving}
                            onClick={() => void onApplyDiffHunk(hunk.hunk_id, "reject")}
                            className="inline-flex items-center gap-1 rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-0.5 text-[10.5px] font-semibold text-[var(--ink-secondary)] hover:border-rose-400 hover:text-rose-600 disabled:opacity-50"
                          >
                            <X className="h-3 w-3" />
                            拒绝
                          </button>
                          <button
                            type="button"
                            disabled={saving}
                            onClick={() => void onApplyDiffHunk(hunk.hunk_id, "accept")}
                            className="inline-flex items-center gap-1 rounded-md bg-emerald-600 px-2 py-0.5 text-[10.5px] font-semibold text-white hover:bg-emerald-700 disabled:opacity-50"
                          >
                            <Check className="h-3 w-3" />
                            采纳
                          </button>
                        </div>
                      </div>
                      <div className="space-y-1.5 p-2.5 font-mono text-[11px] leading-relaxed">
                        {beforeTxt && (
                          <div className="rounded-lg border border-rose-200 bg-rose-50/80 px-2.5 py-1.5 whitespace-pre-wrap text-rose-900 dark:border-rose-800/70 dark:bg-rose-950/35 dark:text-rose-200">
                            - {beforeTxt}
                          </div>
                        )}
                        {afterTxt && (
                          <div className="rounded-lg border border-emerald-200 bg-emerald-50/80 px-2.5 py-1.5 whitespace-pre-wrap text-emerald-900 dark:border-emerald-800/70 dark:bg-emerald-950/35 dark:text-emerald-200">
                            + {afterTxt}
                          </div>
                        )}
                      </div>
                    </div>
                  );
                })
              )}
            </div>
          ) : (
            /* Office Tab */
            <div className="space-y-3 text-xs">
              {artifacts.length === 0 ? (
                <div className="rounded-xl border border-dashed border-[var(--border-default)] p-6 text-center text-[var(--ink-muted)]">
                  当前尚未生成 Office 产物（.docx / .xlsx / .pptx）。可向 AI 下达构建报告、表格或演示文稿指令，或直接使用上方导出按钮。
                </div>
              ) : (
                <>
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-1.5">
                      {artifacts.map((art) => (
                        <button
                          key={art.aid}
                          type="button"
                          onClick={() => setSelectedAid(art.aid)}
                          className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-[11px] font-semibold ${
                            art.aid === activeArtifact?.aid
                              ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                              : "border-[var(--border-default)] bg-[var(--bg-subtle)] text-[var(--ink-secondary)]"
                          }`}
                        >
                          <span className="font-mono uppercase">{art.ext}</span>
                          <span>{art.title || art.filename || art.aid}</span>
                        </button>
                      ))}
                    </div>
                    <button
                      type="button"
                      disabled={officeLoading || !activeArtifact}
                      onClick={() => void loadOfficePreview()}
                      className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] disabled:opacity-50"
                    >
                      <RefreshCw className={`h-3 w-3 ${officeLoading ? "animate-spin" : ""}`} />
                      <span>刷新预览</span>
                    </button>
                  </div>

                  {officeLoading ? (
                    <div className="flex items-center justify-center gap-2 py-12 text-xs text-[var(--ink-muted)]">
                      <Loader2 className="h-4 w-4 animate-spin text-[var(--accent)]" />
                      <span>正在生成 Office 预览...</span>
                    </div>
                  ) : officeError ? (
                    <div className="rounded-xl border border-rose-200 bg-rose-50/80 p-3 text-xs text-rose-800 dark:border-rose-800 dark:bg-rose-950/35 dark:text-rose-200">
                      {officeError}
                    </div>
                  ) : previewBlobUrls.length > 0 ? (
                    <div className="space-y-2.5">
                      <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-2.5 py-1.5 text-[11px]">
                        <div className="flex items-center gap-1.5">
                          <button
                            type="button"
                            disabled={previewPageIdx <= 0}
                            onClick={() => setPreviewPageIdx((i) => Math.max(0, i - 1))}
                            className="rounded border border-[var(--border-default)] bg-[var(--bg-surface)] p-1 disabled:opacity-40"
                          >
                            <ChevronLeft className="h-3.5 w-3.5" />
                          </button>
                          <span className="font-mono">
                            第 {previewPageIdx + 1} / {previewBlobUrls.length} 页
                          </span>
                          <button
                            type="button"
                            disabled={previewPageIdx + 1 >= previewBlobUrls.length}
                            onClick={() =>
                              setPreviewPageIdx((i) => Math.min(previewBlobUrls.length - 1, i + 1))
                            }
                            className="rounded border border-[var(--border-default)] bg-[var(--bg-surface)] p-1 disabled:opacity-40"
                          >
                            <ChevronRight className="h-3.5 w-3.5" />
                          </button>
                        </div>
                        <div className="flex items-center gap-1">
                          <button
                            type="button"
                            onClick={() => setPreviewZoom((z) => Math.max(50, z - 25))}
                            className="rounded border border-[var(--border-default)] bg-[var(--bg-surface)] p-1"
                          >
                            <ZoomOut className="h-3.5 w-3.5" />
                          </button>
                          <span className="min-w-10 text-center font-mono text-[10.5px]">
                            {previewZoom}%
                          </span>
                          <button
                            type="button"
                            onClick={() => setPreviewZoom((z) => Math.min(200, z + 25))}
                            className="rounded border border-[var(--border-default)] bg-[var(--bg-surface)] p-1"
                          >
                            <ZoomIn className="h-3.5 w-3.5" />
                          </button>
                        </div>
                      </div>
                      <div className="flex justify-center overflow-auto rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-3">
                        <img
                          src={previewBlobUrls[previewPageIdx]}
                          alt={`Office 预览第 ${previewPageIdx + 1} 页`}
                          style={{ width: `${previewZoom}%`, maxWidth: previewZoom <= 100 ? "100%" : "none" }}
                          className="rounded border border-[var(--border-default)] bg-white shadow-sm"
                        />
                      </div>
                    </div>
                  ) : officePreview?.inspect ? (
                    <OfficeInspectStructuredView
                      inspect={officePreview.inspect}
                      degradedReason={officePreview.fallback_reason}
                      degradedMessage={officePreview.message}
                    />
                  ) : null}
                </>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
