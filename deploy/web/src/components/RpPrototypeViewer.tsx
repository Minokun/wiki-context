import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowLeft,
  ChevronLeft,
  ChevronRight,
  Download,
  ExternalLink,
  FileCode2,
  Folder,
  Layers,
  Loader2,
  MessageSquareText,
  PanelLeft,
  PanelRight,
  Search,
  ZoomIn,
  ZoomOut,
} from "lucide-react";
import { api } from "../api/client";
import type { RpPageSummary, RpPreviewResponse, RpSitemapNode } from "../types";

interface RpPrototypeViewerProps {
  vaultId: string;
  source: string;
  initialPageIdx?: number | null;
}

export const RpPrototypeViewer: React.FC<RpPrototypeViewerProps> = ({
  vaultId,
  source,
  initialPageIdx,
}) => {
  const [meta, setMeta] = useState<RpPreviewResponse | null>(null);
  const [metaLoading, setMetaLoading] = useState(true);
  const [metaError, setMetaError] = useState("");

  const [currentIdx, setCurrentIdx] = useState<number>(Math.max(0, initialPageIdx ?? 0));
  const [history, setHistory] = useState<number[]>([]);
  const [panelStates, setPanelStates] = useState<Record<number, Record<string, number>>>({});
  const [svgUrl, setSvgUrl] = useState<string>("");
  const [svgLoading, setSvgLoading] = useState(false);
  const [svgError, setSvgError] = useState("");

  const [showTree, setShowTree] = useState(true);
  const [showInspector, setShowInspector] = useState(true);
  const [searchQ, setSearchQ] = useState("");
  const [zoomMode, setZoomMode] = useState<"fit" | number>("fit");
  const [exporting, setExporting] = useState<"" | "html" | "svg">("");
  const [exportErr, setExportErr] = useState("");

  const canvasWrapRef = useRef<HTMLDivElement | null>(null);
  const [canvasAvailW, setCanvasAvailW] = useState<number>(960);

  // Measure available canvas width for "fit" zoom
  useEffect(() => {
    const el = canvasWrapRef.current;
    if (!el) return;
    const update = () => {
      setCanvasAvailW(Math.max(260, el.clientWidth - 40));
    };
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, [showTree, showInspector, meta]);

  // Load RP metadata & sitemap
  useEffect(() => {
    let active = true;
    setMetaLoading(true);
    setMetaError("");
    setMeta(null);
    setHistory([]);
    setPanelStates({});
    void api
      .previewRpSource({ vault_id: vaultId, source })
      .then((res) => {
        if (!active) return;
        setMeta(res);
        const pgs = res.pages || [];
        if (pgs.length > 0) {
          const wanted =
            initialPageIdx !== null && initialPageIdx !== undefined
              ? pgs.find((p) => p.page_idx === initialPageIdx)
              : undefined;
          setCurrentIdx(wanted ? wanted.page_idx : pgs[0].page_idx);
        }
      })
      .catch((err) => {
        if (!active) return;
        setMetaError(err instanceof Error ? err.message : String(err || "原型结构解析失败"));
      })
      .finally(() => {
        if (active) setMetaLoading(false);
      });
    return () => {
      active = false;
    };
  }, [initialPageIdx, source, vaultId]);

  const pages = useMemo(() => meta?.pages || [], [meta?.pages]);
  const pageMap = useMemo(() => {
    const m = new Map<number, RpPageSummary>();
    for (const p of pages) m.set(p.page_idx, p);
    return m;
  }, [pages]);
  const activePage = pageMap.get(currentIdx) || null;
  const currentPos = useMemo(
    () => pages.findIndex((p) => p.page_idx === currentIdx),
    [currentIdx, pages],
  );
  const activePanelState = useMemo(
    () => panelStates[currentIdx] || {},
    [currentIdx, panelStates],
  );
  const activePanelStateKey = useMemo(
    () => JSON.stringify(activePanelState),
    [activePanelState],
  );

  // Fetch rendered SVG for active page & panel states (always rendered inside sandboxed <img>)
  useEffect(() => {
    if (!meta || !activePage) {
      setSvgUrl("");
      return;
    }
    const ctrl = new AbortController();
    let active = true;
    let created = "";
    setSvgLoading(true);
    setSvgError("");
    void api
      .fetchRpPageSvgBlobUrl(
        vaultId,
        source,
        activePage.page_idx,
        Object.keys(activePanelState).length > 0 ? activePanelState : undefined,
        ctrl.signal,
      )
      .then((blobUrl) => {
        if (!active) {
          URL.revokeObjectURL(blobUrl);
          return;
        }
        created = blobUrl;
        setSvgUrl(blobUrl);
      })
      .catch((err) => {
        if (!active || ctrl.signal.aborted) return;
        setSvgUrl("");
        setSvgError(err instanceof Error ? err.message : String(err || "页面 SVG 渲染失败"));
      })
      .finally(() => {
        if (active) setSvgLoading(false);
      });
    return () => {
      active = false;
      ctrl.abort();
      if (created) URL.revokeObjectURL(created);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activePage?.page_idx, activePanelStateKey, meta, source, vaultId]);

  const navigateTo = useCallback(
    (nextIdx: number, pushHistory = true) => {
      if (!pageMap.has(nextIdx) || nextIdx === currentIdx) return;
      if (pushHistory) setHistory((h) => [...h, currentIdx]);
      setCurrentIdx(nextIdx);
      canvasWrapRef.current?.scrollTo({ top: 0, left: 0 });
    },
    [currentIdx, pageMap],
  );

  const handleBack = () => {
    setHistory((h) => {
      if (h.length === 0) return h;
      const prev = h[h.length - 1];
      setCurrentIdx(prev);
      return h.slice(0, -1);
    });
  };

  const handleExport = async (fmt: "html" | "svg") => {
    if (exporting) return;
    setExporting(fmt);
    setExportErr("");
    try {
      await api.downloadRpExport(
        vaultId,
        source,
        fmt,
        fmt === "svg" ? activePage?.page_idx ?? 0 : undefined,
      );
    } catch (err) {
      setExportErr(err instanceof Error ? err.message : String(err || "导出失败"));
    } finally {
      setExporting("");
    }
  };

  const effectiveScale = useMemo(() => {
    const pw = Math.max(100, activePage?.bounds?.w || 800);
    if (zoomMode === "fit") {
      return Math.min(1, canvasAvailW / pw);
    }
    return Math.max(0.1, Math.min(3, zoomMode));
  }, [activePage?.bounds?.w, canvasAvailW, zoomMode]);

  const stageW = Math.round(Math.max(100, activePage?.bounds?.w || 800) * effectiveScale);
  const stageH = Math.round(Math.max(100, activePage?.bounds?.h || 600) * effectiveScale);

  const renderSitemapNodes = (nodes: RpSitemapNode[], depth: number): React.ReactNode => {
    const q = searchQ.trim().toLowerCase();
    return nodes.map((node, idx) => {
      const hasIdx = typeof node.page_idx === "number" && pageMap.has(node.page_idx);
      const matches = !q || node.title.toLowerCase().includes(q);
      const childEls = node.children?.length ? renderSitemapNodes(node.children, q ? 0 : depth + 1) : null;
      if (q && !matches) {
        return <React.Fragment key={`${node.page_id || node.title}-${depth}-${idx}`}>{childEls}</React.Fragment>;
      }
      const isActive = hasIdx && node.page_idx === currentIdx;
      return (
        <React.Fragment key={`${node.page_id || node.title}-${depth}-${idx}`}>
          <button
            type="button"
            disabled={!hasIdx}
            onClick={() => hasIdx && node.page_idx !== null && navigateTo(node.page_idx, true)}
            style={{ paddingLeft: `${10 + (q ? 0 : depth) * 14}px` }}
            className={`flex w-full items-center gap-1.5 border-l-2 py-1.5 pr-2 text-left text-[11.5px] transition-colors ${
              isActive
                ? "border-[var(--accent)] bg-[var(--accent-soft)] font-semibold text-[var(--accent)]"
                : hasIdx
                  ? "border-transparent text-[var(--ink-primary)] hover:bg-[var(--bg-subtle)]"
                  : "cursor-default border-transparent font-semibold text-[var(--ink-muted)]"
            }`}
          >
            {hasIdx ? (
              <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-current opacity-60" />
            ) : (
              <Folder className="h-3 w-3 shrink-0 opacity-70" />
            )}
            <span className="truncate">{node.title}</span>
          </button>
          {childEls}
        </React.Fragment>
      );
    });
  };

  if (metaLoading) {
    return (
      <div className="flex items-center justify-center gap-2 rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] py-20 text-xs text-[var(--ink-muted)]">
        <Loader2 className="h-4 w-4 animate-spin text-[var(--accent)]" />
        <span>正在解析 Axure RP 原型结构...</span>
      </div>
    );
  }

  if (metaError || !meta) {
    return (
      <div className="rounded-2xl border border-rose-200 bg-rose-50/80 p-6 text-xs text-rose-800 dark:border-rose-800 dark:bg-rose-950/35 dark:text-rose-200">
        {metaError || "无法解析该 .rp 原型文件，请切换「渲染视图」查看提取文本。"}
      </div>
    );
  }

  return (
    <div className="flex h-[calc(100vh-190px)] min-h-[540px] flex-col overflow-hidden rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] shadow-2xs">
      {/* Toolbar */}
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-[var(--border-default)] bg-[var(--bg-subtle)]/70 px-3 py-2 text-[11px]">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <button
            type="button"
            onClick={() => setShowTree((v) => !v)}
            title="显示/隐藏页面目录"
            className="inline-flex items-center gap-1 rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-1 text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
          >
            <PanelLeft className="h-3.5 w-3.5" />
            <span>目录</span>
          </button>
          <button
            type="button"
            disabled={history.length === 0}
            onClick={handleBack}
            title="返回上一跳转页"
            className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] p-1 text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] disabled:opacity-40"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
          </button>
          <span className="rounded bg-[var(--accent-soft)] px-2 py-0.5 font-mono text-[10.5px] font-semibold text-[var(--accent)]">
            {meta.axure_version ? `Axure RP ${meta.axure_version}` : "Axure RP"}
          </span>
          <span className="max-w-[260px] truncate font-medium text-[var(--ink-primary)]">
            {(activePage?.trail || [activePage?.title || ""]).join(" / ")}
          </span>
          <span className="font-mono text-[var(--ink-muted)]">
            {currentPos >= 0 ? `${currentPos + 1} / ${pages.length}` : `0 / ${pages.length}`}
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            disabled={currentPos <= 0}
            onClick={() => currentPos > 0 && navigateTo(pages[currentPos - 1].page_idx, true)}
            className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] p-1 text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] disabled:opacity-40"
            title="上一页"
          >
            <ChevronLeft className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            disabled={currentPos < 0 || currentPos >= pages.length - 1}
            onClick={() =>
              currentPos >= 0 &&
              currentPos < pages.length - 1 &&
              navigateTo(pages[currentPos + 1].page_idx, true)
            }
            className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] p-1 text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] disabled:opacity-40"
            title="下一页"
          >
            <ChevronRight className="h-3.5 w-3.5" />
          </button>

          <span className="mx-0.5 h-4 w-px bg-[var(--border-default)]" />

          <button
            type="button"
            onClick={() => setZoomMode(Math.max(0.15, effectiveScale / 1.25))}
            className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] p-1 text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
            title="缩小"
          >
            <ZoomOut className="h-3.5 w-3.5" />
          </button>
          <button
            type="button"
            onClick={() => setZoomMode("fit")}
            className={`rounded-md border px-2 py-1 font-mono text-[10.5px] ${
              zoomMode === "fit"
                ? "border-[var(--accent)] bg-[var(--accent-soft)] font-semibold text-[var(--accent)]"
                : "border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-secondary)]"
            }`}
          >
            适应 {Math.round(effectiveScale * 100)}%
          </button>
          <button
            type="button"
            onClick={() => setZoomMode(1)}
            className={`rounded-md border px-2 py-1 font-mono text-[10.5px] ${
              zoomMode === 1
                ? "border-[var(--accent)] bg-[var(--accent-soft)] font-semibold text-[var(--accent)]"
                : "border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-secondary)]"
            }`}
          >
            100%
          </button>
          <button
            type="button"
            onClick={() => setZoomMode(Math.min(3, effectiveScale * 1.25))}
            className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] p-1 text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
            title="放大"
          >
            <ZoomIn className="h-3.5 w-3.5" />
          </button>

          <span className="mx-0.5 h-4 w-px bg-[var(--border-default)]" />

          <button
            type="button"
            disabled={!!exporting || !activePage}
            onClick={() => void handleExport("svg")}
            className="inline-flex items-center gap-1 rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1 font-medium text-[var(--ink-primary)] hover:border-[var(--accent)] hover:text-[var(--accent)] disabled:opacity-45"
          >
            {exporting === "svg" ? <Loader2 className="h-3 w-3 animate-spin" /> : <FileCode2 className="h-3 w-3" />}
            <span>导出 SVG</span>
          </button>
          <button
            type="button"
            disabled={!!exporting}
            onClick={() => void handleExport("html")}
            className="inline-flex items-center gap-1 rounded-md bg-[var(--accent)] px-2.5 py-1 font-medium text-white hover:opacity-90 disabled:opacity-45"
          >
            {exporting === "html" ? <Loader2 className="h-3 w-3 animate-spin" /> : <Download className="h-3 w-3" />}
            <span>导出离线 HTML</span>
          </button>
          <button
            type="button"
            onClick={() => setShowInspector((v) => !v)}
            title="显示/隐藏批注与面板"
            className="inline-flex items-center gap-1 rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-1 text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
          >
            <PanelRight className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      {(exportErr || (meta.warnings && meta.warnings.length > 0)) && (
        <div className="shrink-0 border-b border-amber-200 bg-amber-50/70 px-3 py-1.5 text-[11px] text-amber-800 dark:border-amber-800 dark:bg-amber-950/35 dark:text-amber-200">
          {exportErr ? `导出失败：${exportErr}` : meta.warnings?.join("；")}
        </div>
      )}

      {/* Main Split Body */}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        {/* Sitemap Tree */}
        {showTree && (
          <aside className="flex w-56 shrink-0 flex-col border-r border-[var(--border-default)] bg-[var(--bg-surface)]">
            <div className="border-b border-[var(--border-subtle)] p-2">
              <div className="relative">
                <Search className="pointer-events-none absolute left-2 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--ink-muted)]" />
                <input
                  type="search"
                  value={searchQ}
                  onChange={(e) => setSearchQ(e.target.value)}
                  placeholder="搜索页面..."
                  className="w-full rounded-md border border-[var(--border-default)] bg-[var(--bg-subtle)] py-1 pl-7 pr-2 text-[11.5px] text-[var(--ink-primary)] outline-none focus:border-[var(--accent)] focus:bg-[var(--bg-surface)]"
                />
              </div>
            </div>
            <nav className="flex-1 overflow-y-auto py-1">
              {meta.sitemap && meta.sitemap.length > 0 ? (
                renderSitemapNodes(meta.sitemap, 0)
              ) : (
                <div className="px-3 py-4 text-[11px] text-[var(--ink-muted)]">暂无页面目录</div>
              )}
            </nav>
          </aside>
        )}

        {/* Canvas Stage */}
        <div
          ref={canvasWrapRef}
          className="relative flex min-w-0 flex-1 items-start justify-center overflow-auto bg-[var(--bg-canvas)] p-5"
        >
          {svgLoading && !svgUrl ? (
            <div className="flex items-center gap-2 py-24 text-xs text-[var(--ink-muted)]">
              <Loader2 className="h-4 w-4 animate-spin text-[var(--accent)]" />
              <span>正在渲染页面可视化图...</span>
            </div>
          ) : svgError ? (
            <div className="rounded-xl border border-rose-200 bg-rose-50/80 px-4 py-3 text-xs text-rose-700 dark:border-rose-800 dark:bg-rose-950/35 dark:text-rose-300">
              {svgError}
            </div>
          ) : svgUrl && activePage ? (
            <div
              style={{ width: `${stageW}px`, height: `${stageH}px` }}
              className="relative shrink-0 rounded-xs bg-white shadow-md ring-1 ring-black/5"
            >
              <img
                src={svgUrl}
                alt={activePage.title}
                draggable={false}
                className="pointer-events-none block h-full w-full select-none"
              />
              {svgLoading && (
                <div className="absolute right-2 top-2 rounded-full bg-black/55 p-1.5 text-white">
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                </div>
              )}
              {(activePage.link_hotspots || []).map((hs, idx) => {
                if (hs.kind === "page" && typeof hs.target_page_idx === "number" && pageMap.has(hs.target_page_idx)) {
                  const targetIdx = hs.target_page_idx;
                  return (
                    <button
                      key={`hs-${idx}`}
                      type="button"
                      title={`跳转至：${hs.label || `页面 ${targetIdx + 1}`}`}
                      onClick={() => navigateTo(targetIdx, true)}
                      style={{
                        left: `${hs.nx * 100}%`,
                        top: `${hs.ny * 100}%`,
                        width: `${hs.nw * 100}%`,
                        height: `${hs.nh * 100}%`,
                      }}
                      className="absolute cursor-pointer border border-transparent bg-transparent transition-colors hover:border-[var(--accent)]/70 hover:bg-[var(--accent)]/12"
                    />
                  );
                }
                if (hs.kind === "url" && hs.url && /^https?:\/\//i.test(hs.url)) {
                  return (
                    <a
                      key={`hs-${idx}`}
                      href={hs.url}
                      target="_blank"
                      rel="noopener noreferrer"
                      title={`打开链接：${hs.url}`}
                      style={{
                        left: `${hs.nx * 100}%`,
                        top: `${hs.ny * 100}%`,
                        width: `${hs.nw * 100}%`,
                        height: `${hs.nh * 100}%`,
                      }}
                      className="absolute block border border-transparent bg-transparent transition-colors hover:border-[var(--accent)]/70 hover:bg-[var(--accent)]/12"
                    />
                  );
                }
                return null;
              })}
            </div>
          ) : null}
        </div>

        {/* Right Inspector Drawer */}
        {showInspector && activePage && (
          <aside className="w-64 shrink-0 space-y-4 overflow-y-auto border-l border-[var(--border-default)] bg-[var(--bg-surface)] p-3 text-xs">
            {(activePage.dynamic_panels || []).length > 0 && (
              <div className="space-y-2">
                <div className="flex items-center gap-1.5 text-[11px] font-bold text-[var(--ink-secondary)]">
                  <Layers className="h-3.5 w-3.5 text-[var(--accent)]" />
                  <span>动态面板状态 ({activePage.dynamic_panels.length})</span>
                </div>
                {activePage.dynamic_panels.map((dp) => (
                  <label key={dp.id} className="block space-y-1">
                    <span className="block truncate text-[11px] font-medium text-[var(--ink-primary)]">
                      {dp.name}
                    </span>
                    <select
                      value={activePanelState[dp.id] ?? 0}
                      onChange={(e) => {
                        const val = Number(e.target.value) || 0;
                        setPanelStates((prev) => ({
                          ...prev,
                          [currentIdx]: {
                            ...(prev[currentIdx] || {}),
                            [dp.id]: val,
                          },
                        }));
                      }}
                      className="w-full rounded-md border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2 py-1 text-[11.5px] text-[var(--ink-primary)] outline-none focus:border-[var(--accent)]"
                    >
                      {dp.states.map((st) => (
                        <option key={st.id} value={st.idx}>
                          {st.name}
                        </option>
                      ))}
                    </select>
                  </label>
                ))}
              </div>
            )}

            <div className="space-y-1.5">
              <div className="flex items-center gap-1.5 text-[11px] font-bold text-[var(--ink-secondary)]">
                <MessageSquareText className="h-3.5 w-3.5 text-amber-500" />
                <span>页面批注 ({(activePage.annotations || []).length})</span>
              </div>
              {(activePage.annotations || []).length === 0 ? (
                <div className="text-[11px] text-[var(--ink-muted)]">当前页面无批注</div>
              ) : (
                activePage.annotations.map((note, idx) => (
                  <div
                    key={`ann-${idx}`}
                    className="break-words rounded-lg border border-amber-200 bg-amber-50/75 p-2 text-[11px] leading-relaxed text-amber-900 dark:border-amber-800 dark:bg-amber-950/35 dark:text-amber-200"
                  >
                    {note}
                  </div>
                ))
              )}
            </div>

            <div className="space-y-1.5">
              <div className="flex items-center gap-1.5 text-[11px] font-bold text-[var(--ink-secondary)]">
                <ExternalLink className="h-3.5 w-3.5 text-[var(--accent)]" />
                <span>交互跳转 ({(activePage.links || []).length})</span>
              </div>
              {(activePage.links || []).length === 0 ? (
                <div className="text-[11px] text-[var(--ink-muted)]">当前页面无交互跳转</div>
              ) : (
                <div className="flex flex-wrap gap-1.5">
                  {activePage.links.map((lk, idx) => {
                    if (
                      lk.kind === "page" &&
                      typeof lk.target_page_idx === "number" &&
                      pageMap.has(lk.target_page_idx)
                    ) {
                      const targetIdx = lk.target_page_idx;
                      return (
                        <button
                          key={`lk-${idx}`}
                          type="button"
                          onClick={() => navigateTo(targetIdx, true)}
                          className="rounded-full border border-[var(--border-default)] bg-[var(--accent-soft)] px-2.5 py-0.5 text-[11px] font-medium text-[var(--accent)] hover:border-[var(--accent)]"
                        >
                          → {lk.label || `页面 ${targetIdx + 1}`}
                        </button>
                      );
                    }
                    if (lk.kind === "url" && lk.url && /^https?:\/\//i.test(lk.url)) {
                      return (
                        <a
                          key={`lk-${idx}`}
                          href={lk.url}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="rounded-full border border-[var(--border-default)] bg-[var(--accent-soft)] px-2.5 py-0.5 text-[11px] font-medium text-[var(--accent)] hover:border-[var(--accent)]"
                        >
                          ↗ {lk.label || lk.url}
                        </a>
                      );
                    }
                    return null;
                  })}
                </div>
              )}
            </div>
          </aside>
        )}
      </div>
    </div>
  );
};
