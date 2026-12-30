import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertCircle,
  ArrowLeft,
  BookOpen,
  Check,
  ChevronLeft,
  ChevronRight,
  Copy,
  FileCode2,
  FileSpreadsheet,
  FileText,
  FolderOpen,
  Image as ImageIcon,
  Layers,
  Loader2,
  MapPin,
  RefreshCw,
  RotateCcw,
  ZoomIn,
  ZoomOut,
} from "lucide-react";
import { api } from "../api/client";
import { OfficeInspectStructuredView } from "../components/DocumentStudioPane";
import { RpPrototypeViewer } from "../components/RpPrototypeViewer";
import { SafeMarkdownView } from "../components/SafeMarkdownView";
import { copyToClipboard } from "../platform/adapter";
import type { CitationReadResponse, OfficePreviewResponse } from "../types";
import { classifyCitationBadge, splitDocumentForHighlight } from "../utils/assistantPoolRules";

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
  originSources: string[];
}

type ViewerMode = "pdf_page" | "pdf_embed" | "image" | "office" | "axure" | "rendered" | "raw";

function parseIntParam(raw: string | null): number | null {
  if (raw === null || raw.trim() === "") return null;
  const n = Number(raw);
  return Number.isInteger(n) ? n : null;
}

function parseJsonStringList(raw: string | null): string[] {
  if (!raw) return [];
  try {
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      return parsed.map((x) => String(x || "").trim()).filter(Boolean);
    }
  } catch {
    return [];
  }
  return [];
}

function parseInitialParams(): InitialCitationParams {
  const qs = new URLSearchParams(typeof window !== "undefined" ? window.location.search : "");
  return {
    vaultId: (qs.get("vault_id") || "").trim(),
    vaultName: (qs.get("vault_name") || "").trim(),
    source: (qs.get("source") || "").trim(),
    heading: (qs.get("heading") || "").trim(),
    lineStart: parseIntParam(qs.get("line_start")),
    lineEnd: parseIntParam(qs.get("line_end")),
    pageNum: parseIntParam(qs.get("page_num")),
    citationNum: parseIntParam(qs.get("n")),
    errata: parseJsonStringList(qs.get("errata")),
    originSources: parseJsonStringList(qs.get("origin_sources")),
  };
}

export const CitationViewerPage: React.FC = () => {
  const initial = useMemo(() => parseInitialParams(), []);
  const [activeSource, setActiveSource] = useState<string>(initial.source);
  const [activeHeading, setActiveHeading] = useState<string>(initial.heading);
  const [rangeStart, setRangeStart] = useState<number | null>(initial.lineStart);
  const [rangeEnd, setRangeEnd] = useState<number | null>(initial.lineEnd);
  const [pageNum, setPageNum] = useState<number | null>(initial.pageNum);
  const [viewMode, setViewMode] = useState<ViewerMode>("rendered");
  const [modeInitializedForSource, setModeInitializedForSource] = useState<string>("");
  const [loading, setLoading] = useState(true);
  const [resp, setResp] = useState<CitationReadResponse | null>(null);
  const [copied, setCopied] = useState(false);

  // Native open feedback
  const [openingNative, setOpeningNative] = useState(false);
  const [openNativeMsg, setOpenNativeMsg] = useState<{ ok: boolean; text: string } | null>(null);

  // PDF & Image binary viewer state
  const [pdfPageUrl, setPdfPageUrl] = useState<string>("");
  const [pdfPageLoading, setPdfPageLoading] = useState(false);
  const [pdfPageError, setPdfPageError] = useState<string>("");
  const [pdfPageText, setPdfPageText] = useState<string>("");
  const [pdfPageJumpInput, setPdfPageJumpInput] = useState<string>("");
  const [sourceFileUrl, setSourceFileUrl] = useState<string>("");
  const [sourceFileLoading, setSourceFileLoading] = useState(false);
  const [sourceFileError, setSourceFileError] = useState<string>("");
  const [zoomPct, setZoomPct] = useState<number>(100);

  // Office structured & optional page preview state
  const [officePreview, setOfficePreview] = useState<OfficePreviewResponse | null>(null);
  const [officeLoading, setOfficeLoading] = useState(false);
  const [officeError, setOfficeError] = useState("");
  const [officeSubMode, setOfficeSubMode] = useState<"structured" | "pages">("structured");
  const [officePageUrls, setOfficePageUrls] = useState<string[]>([]);
  const [officePageIdx, setOfficePageIdx] = useState(0);

  const highlightRef = useRef<HTMLDivElement | null>(null);
  const lastScrolledKeyRef = useRef<string>("");

  const isViewingOriginSwitch = activeSource !== initial.source;

  const loadContent = useCallback(
    async (opts: {
      source: string;
      heading: string;
      startLine: number | null;
      endLine: number | null;
      page: number | null;
    }) => {
      if (!initial.vaultId || !opts.source) {
        setResp({ status: "invalid", error: "缺少知识库 ID 或文档路径参数" });
        setLoading(false);
        return;
      }
      setLoading(true);
      try {
        const res = await api.readAssistantCitation({
          vault_id: initial.vaultId,
          source: opts.source,
          start_line: opts.page === null ? opts.startLine : null,
          end_line: opts.page === null ? opts.endLine : null,
          page_num: opts.page,
          mode: "lines",
          full_document: true,
          heading: opts.heading,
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
    [initial.vaultId],
  );

  useEffect(() => {
    void loadContent({
      source: activeSource,
      heading: activeHeading,
      startLine: rangeStart,
      endLine: rangeEnd,
      page: pageNum,
    });
  }, [activeHeading, activeSource, loadContent, pageNum, rangeEnd, rangeStart]);

  useEffect(() => {
    const fileName = activeSource.split("/").pop() || activeSource || "原文查看";
    const prefix = initial.citationNum ? `[${initial.citationNum}] ` : "";
    document.title = `${prefix}${fileName} · 原文查看`;
  }, [activeSource, initial.citationNum]);

  // Auto-select the best view mode & PDF page once metadata resolves for activeSource
  useEffect(() => {
    if (!resp || resp.status !== "ok") return;
    if (modeInitializedForSource === activeSource) return;

    const kind = String(resp.source_file_kind || "").toLowerCase();
    const hasOrig = Boolean(resp.has_original_file);
    const isOfficeExt = /\.(docx|xlsx|pptx)$/i.test(activeSource);
    const isAxureExt = /\.rp$/i.test(activeSource);
    if (kind === "pdf" && hasOrig) {
      const resolvedP = resp.resolved_page_num ?? (isViewingOriginSwitch ? 0 : initial.pageNum ?? 0);
      if (resolvedP !== null && resolvedP !== undefined && pageNum === null) {
        setPageNum(Math.max(0, Number(resolvedP)));
      }
      setViewMode(resp.pdftoppm_available ? "pdf_page" : "pdf_embed");
    } else if (kind === "image" && hasOrig) {
      setViewMode("image");
    } else if ((kind === "axure" || isAxureExt) && hasOrig) {
      setViewMode("axure");
    } else if ((kind === "office" || isOfficeExt) && hasOrig) {
      setViewMode("office");
    } else if (kind === "text") {
      setViewMode("raw");
    } else {
      setViewMode("rendered");
    }
    setModeInitializedForSource(activeSource);
  }, [activeSource, initial.pageNum, isViewingOriginSwitch, modeInitializedForSource, pageNum, resp]);

  const currentPdfPage = useMemo(() => {
    const raw = pageNum ?? resp?.resolved_page_num ?? resp?.page_num ?? 0;
    return Math.max(0, Number(raw) || 0);
  }, [pageNum, resp?.page_num, resp?.resolved_page_num]);

  useEffect(() => {
    setPdfPageJumpInput(String(currentPdfPage + 1));
  }, [currentPdfPage]);

  // Load rendered PNG for PDF page mode + companion extracted text for that page
  useEffect(() => {
    if (
      viewMode !== "pdf_page" ||
      resp?.status !== "ok" ||
      resp.source_file_kind !== "pdf" ||
      !resp.has_original_file
    ) {
      setPdfPageUrl("");
      setPdfPageError("");
      return;
    }
    const ctrl = new AbortController();
    let active = true;
    let created = "";
    setPdfPageLoading(true);
    setPdfPageError("");

    void (async () => {
      try {
        const [imgUrl, txtResp] = await Promise.all([
          api.fetchAssistantPdfPageBlobUrl(initial.vaultId, activeSource, currentPdfPage, 150, ctrl.signal),
          api
            .readAssistantCitation({
              vault_id: initial.vaultId,
              source: activeSource,
              page_num: currentPdfPage,
              mode: "lines",
            })
            .catch(() => null),
        ]);
        if (!active) {
          URL.revokeObjectURL(imgUrl);
          return;
        }
        created = imgUrl;
        setPdfPageUrl(imgUrl);
        if (txtResp && txtResp.status === "ok") {
          setPdfPageText(String(txtResp.content || txtResp.text || ""));
        } else {
          setPdfPageText("");
        }
      } catch (err) {
        if (!active || ctrl.signal.aborted) return;
        setPdfPageUrl("");
        setPdfPageError(err instanceof Error ? err.message : String(err || "PDF 页面渲染失败"));
      } finally {
        if (active) setPdfPageLoading(false);
      }
    })();

    return () => {
      active = false;
      ctrl.abort();
      if (created) URL.revokeObjectURL(created);
    };
  }, [activeSource, currentPdfPage, initial.vaultId, resp?.has_original_file, resp?.source_file_kind, resp?.status, viewMode]);

  // Load raw binary file blob URL for Image or Full PDF embed mode
  useEffect(() => {
    const needBlob =
      resp?.status === "ok" &&
      Boolean(resp.has_original_file) &&
      ((viewMode === "image" && resp.source_file_kind === "image") ||
        (viewMode === "pdf_embed" && resp.source_file_kind === "pdf"));
    if (!needBlob) {
      setSourceFileUrl("");
      setSourceFileError("");
      return;
    }
    const ctrl = new AbortController();
    let active = true;
    let created = "";
    setSourceFileLoading(true);
    setSourceFileError("");

    void (async () => {
      try {
        const res = await api.fetchAssistantSourceFileBlobUrl(initial.vaultId, activeSource, ctrl.signal);
        if (!active) {
          URL.revokeObjectURL(res.url);
          return;
        }
        created = res.url;
        setSourceFileUrl(res.url);
      } catch (err) {
        if (!active || ctrl.signal.aborted) return;
        setSourceFileUrl("");
        setSourceFileError(err instanceof Error ? err.message : String(err || "原资料加载失败"));
      } finally {
        if (active) setSourceFileLoading(false);
      }
    })();

    return () => {
      active = false;
      ctrl.abort();
      if (created) URL.revokeObjectURL(created);
    };
  }, [activeSource, initial.vaultId, resp?.has_original_file, resp?.source_file_kind, resp?.status, viewMode]);

  // Load Office structured preview + optional rendered PNG pages
  useEffect(() => {
    const isOfficeSource =
      resp?.status === "ok" &&
      Boolean(resp.has_original_file) &&
      (resp.source_file_kind === "office" || /\.(docx|xlsx|pptx)$/i.test(activeSource));
    if (viewMode !== "office" || !isOfficeSource) {
      return;
    }
    let active = true;
    setOfficeLoading(true);
    setOfficeError("");
    void api
      .previewOfficeArtifact({
        vault_id: initial.vaultId,
        source: activeSource,
      })
      .then((res) => {
        if (!active) return;
        setOfficePreview(res);
        setOfficePageIdx(0);
        setOfficeSubMode(res.preview_urls && res.preview_urls.length > 0 ? "pages" : "structured");
      })
      .catch((err) => {
        if (!active) return;
        setOfficeError(err instanceof Error ? err.message : String(err || "Office 预览失败"));
      })
      .finally(() => {
        if (active) setOfficeLoading(false);
      });
    return () => {
      active = false;
    };
  }, [activeSource, initial.vaultId, resp?.has_original_file, resp?.source_file_kind, resp?.status, viewMode]);

  const officePreviewUrlsKey = (officePreview?.preview_urls || []).join("\n");
  useEffect(() => {
    const urls = officePreview?.preview_urls || [];
    if (urls.length === 0) {
      setOfficePageUrls([]);
      return;
    }
    const ctrl = new AbortController();
    let active = true;
    const created: string[] = [];
    void Promise.all(
      urls.map(async (u) => {
        try {
          const b = await api.fetchWorkspacePreviewBlobUrl(u, ctrl.signal);
          created.push(b);
          return b;
        } catch {
          return "";
        }
      }),
    ).then((resolved) => {
      if (!active) {
        for (const b of created) URL.revokeObjectURL(b);
        return;
      }
      setOfficePageUrls(resolved.filter(Boolean));
    });
    return () => {
      active = false;
      ctrl.abort();
      for (const b of created) URL.revokeObjectURL(b);
    };
  }, [officePreviewUrlsKey, officePreview?.preview_urls]);

  const rawText = resp?.status === "ok" ? String(resp.content || resp.text || "") : "";
  const displayStartLine = resp?.start_line ?? rangeStart ?? 1;
  const hlStart = isViewingOriginSwitch ? null : (resp?.highlight_start ?? initial.lineStart);
  const hlEnd = isViewingOriginSwitch ? null : (resp?.highlight_end ?? initial.lineEnd ?? hlStart);

  const docSplit = useMemo(
    () => splitDocumentForHighlight(rawText, displayStartLine, hlStart, hlEnd),
    [displayStartLine, hlEnd, hlStart, rawText],
  );

  const rawLines = useMemo(() => (rawText ? rawText.replace(/\r\n?/g, "\n").split("\n") : []), [rawText]);
  const rawFrontmatterLines = useMemo(
    () => (docSplit.frontmatterLineCount > 0 ? rawLines.slice(0, docSplit.frontmatterLineCount) : []),
    [docSplit.frontmatterLineCount, rawLines],
  );
  const rawBodyLines = useMemo(
    () => rawLines.slice(docSplit.frontmatterLineCount),
    [docSplit.frontmatterLineCount, rawLines],
  );

  // Auto-scroll to highlighted line/block in rendered or raw mode
  useEffect(() => {
    if (loading || resp?.status !== "ok") return;
    if (viewMode !== "rendered" && viewMode !== "raw") return;
    if (!docSplit.hasHighlight) return;
    const scrollKey = `${activeSource}|${viewMode}|${hlStart ?? ""}|${hlEnd ?? ""}|${displayStartLine}`;
    if (lastScrolledKeyRef.current === scrollKey) return;
    const timer = setTimeout(() => {
      if (highlightRef.current) {
        highlightRef.current.scrollIntoView({ behavior: "smooth", block: "center" });
        lastScrolledKeyRef.current = scrollKey;
      }
    }, 80);
    return () => clearTimeout(timer);
  }, [activeSource, displayStartLine, docSplit.hasHighlight, hlEnd, hlStart, loading, resp?.status, viewMode]);

  const mergedErrata = useMemo(() => {
    const seen = new Set<string>();
    const out: string[] = [];
    if (!isViewingOriginSwitch) {
      for (const txt of initial.errata) {
        if (txt && !seen.has(txt)) {
          seen.add(txt);
          out.push(txt);
        }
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
  }, [initial.errata, isViewingOriginSwitch, resp?.errata_pins]);

  const mergedOriginSources = useMemo(() => {
    const seen = new Set<string>();
    const out: string[] = [];
    const list = [
      ...(resp?.origin_sources || []),
      ...(!isViewingOriginSwitch ? initial.originSources : []),
    ];
    for (const item of list) {
      const s = String(item || "").trim();
      if (s && s !== activeSource && !seen.has(s)) {
        seen.add(s);
        out.push(s);
      }
    }
    return out;
  }, [activeSource, initial.originSources, isViewingOriginSwitch, resp?.origin_sources]);

  const badge = useMemo(() => classifyCitationBadge(activeSource), [activeSource]);

  const locLabel = useMemo(() => {
    const isPdf = resp?.source_file_kind === "pdf";
    const activePage = isPdf ? currentPdfPage : (resp?.page_num ?? pageNum);
    if (activePage !== null && activePage !== undefined) {
      const tot = resp?.total_pages ? ` / ${resp.total_pages}` : "";
      return `第 ${Number(activePage) + 1}${tot} 页`;
    }
    if (hlStart !== null && hlStart !== undefined && !isViewingOriginSwitch) {
      const e = hlEnd ?? hlStart;
      return e > hlStart ? `引用 L${hlStart}-${e}` : `引用 L${hlStart}`;
    }
    const st = resp?.start_line ?? rangeStart;
    const en = resp?.end_line ?? rangeEnd;
    if (st !== null && st !== undefined) {
      return en !== null && en !== undefined ? `L${st}-${en}` : `L${st}+`;
    }
    return "全文";
  }, [
    currentPdfPage,
    hlEnd,
    hlStart,
    isViewingOriginSwitch,
    pageNum,
    rangeEnd,
    rangeStart,
    resp?.end_line,
    resp?.page_num,
    resp?.source_file_kind,
    resp?.start_line,
    resp?.total_pages,
  ]);

  const handleCopy = () => {
    const textToCopy = viewMode === "pdf_page" && pdfPageText ? pdfPageText : rawText;
    if (!textToCopy) return;
    void copyToClipboard(textToCopy).then((ok) => {
      if (ok) {
        setCopied(true);
        setTimeout(() => setCopied(false), 1500);
      }
    });
  };

  const handleOpenNative = async () => {
    if (!initial.vaultId || !activeSource || openingNative) return;
    setOpeningNative(true);
    setOpenNativeMsg(null);
    try {
      const res = await api.openAssistantSourceFile(initial.vaultId, activeSource);
      setOpenNativeMsg({
        ok: true,
        text: `已打开 ${res.file_name || activeSource.split("/").pop() || "原文件"}`,
      });
    } catch (err) {
      setOpenNativeMsg({
        ok: false,
        text: err instanceof Error ? err.message : String(err || "打开原文件失败"),
      });
    } finally {
      setOpeningNative(false);
      setTimeout(() => setOpenNativeMsg(null), 3200);
    }
  };

  const switchToSource = (src: string, restoreInitial = false) => {
    lastScrolledKeyRef.current = "";
    setModeInitializedForSource("");
    setZoomPct(100);
    setActiveSource(src);
    if (restoreInitial) {
      setActiveHeading(initial.heading);
      setRangeStart(initial.lineStart);
      setRangeEnd(initial.lineEnd);
      setPageNum(initial.pageNum);
    } else {
      setActiveHeading("");
      setRangeStart(null);
      setRangeEnd(null);
      setPageNum(null);
    }
  };

  const expandUp = () => {
    const curStart = resp?.start_line ?? rangeStart ?? 1;
    const curEnd = resp?.end_line ?? rangeEnd ?? curStart + 80;
    setPageNum(null);
    setRangeStart(Math.max(1, curStart - 80));
    setRangeEnd(curEnd);
  };

  const expandDown = () => {
    const curStart = resp?.start_line ?? rangeStart ?? 1;
    const curEnd = resp?.end_line ?? rangeEnd ?? curStart + 80;
    setPageNum(null);
    setRangeStart(curStart);
    setRangeEnd(curEnd + 80);
  };

  const scrollToCitation = () => {
    if (resp?.source_file_kind === "pdf") {
      const targetP = resp.resolved_page_num ?? initial.pageNum ?? 0;
      setPageNum(Math.max(0, Number(targetP)));
      return;
    }
    setPageNum(initial.pageNum);
    setRangeStart(initial.lineStart);
    setRangeEnd(initial.lineEnd);
    setTimeout(() => {
      highlightRef.current?.scrollIntoView({ behavior: "smooth", block: "center" });
    }, 60);
  };

  const isPdfOrig = resp?.status === "ok" && resp.source_file_kind === "pdf" && Boolean(resp.has_original_file);
  const isImageOrig = resp?.status === "ok" && resp.source_file_kind === "image" && Boolean(resp.has_original_file);
  const isOfficeOrig =
    resp?.status === "ok" &&
    Boolean(resp.has_original_file) &&
    (resp.source_file_kind === "office" || /\.(docx|xlsx|pptx)$/i.test(activeSource));
  const isAxureOrig =
    resp?.status === "ok" &&
    Boolean(resp.has_original_file) &&
    (resp.source_file_kind === "axure" || /\.rp$/i.test(activeSource));
  const isPaged =
    isPdfOrig || pageNum !== null || (resp?.page_num !== undefined && resp?.page_num !== null);
  const totalPages = resp?.total_pages ?? null;
  const isAtInitial =
    !isViewingOriginSwitch &&
    pageNum === (resp?.resolved_page_num ?? initial.pageNum) &&
    rangeStart === initial.lineStart &&
    rangeEnd === initial.lineEnd;

  return (
    <div className="flex h-screen flex-col bg-[var(--bg-canvas)] text-[var(--ink-primary)]">
      {/* Sticky Header */}
      <header className="shrink-0 border-b border-[var(--border-default)] bg-[var(--bg-surface)] px-5 py-3 shadow-2xs">
        <div className="mx-auto flex max-w-6xl flex-wrap items-start justify-between gap-3">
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
              <span className="rounded-md bg-[var(--accent-soft)] px-2 py-0.5 text-[10.5px] font-semibold text-[var(--accent)]">
                {badge.label}
              </span>
              <span className="rounded-md bg-[var(--bg-muted)] px-2 py-0.5 font-mono text-[11px] font-semibold text-[var(--ink-primary)]">
                {locLabel}
              </span>
              {resp?.truncated && (
                <span className="rounded-md border border-amber-300 bg-amber-50 px-2 py-0.5 text-[10.5px] font-medium text-amber-800 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-200">
                  长文档窗口展示，可继续向上/下扩展
                </span>
              )}
              {isViewingOriginSwitch && (
                <button
                  type="button"
                  onClick={() => switchToSource(initial.source, true)}
                  className="inline-flex items-center gap-1 rounded-md border border-[var(--accent)]/40 bg-[var(--accent-soft)] px-2 py-0.5 text-[10.5px] font-semibold text-[var(--accent)] hover:bg-[var(--accent)]/15"
                >
                  <ArrowLeft className="h-3 w-3" />
                  <span>返回原引用</span>
                </button>
              )}
            </div>
            <h1 className="truncate font-mono text-sm font-bold text-[var(--ink-primary)]" title={activeSource}>
              {activeSource || "未知文档"}
            </h1>
            {activeHeading && (
              <div className="truncate text-xs text-[var(--ink-secondary)]">章节：{activeHeading}</div>
            )}
          </div>

          <div className="flex shrink-0 flex-wrap items-center gap-1.5">
            {/* View Mode Switcher */}
            <div className="inline-flex rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] p-0.5 text-xs">
              {isPdfOrig && resp?.pdftoppm_available && (
                <button
                  type="button"
                  onClick={() => setViewMode("pdf_page")}
                  className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-medium transition-colors ${
                    viewMode === "pdf_page"
                      ? "bg-[var(--bg-surface)] text-[var(--accent)] shadow-2xs"
                      : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                  }`}
                >
                  <ImageIcon className="h-3.5 w-3.5" />
                  <span>原始页面</span>
                </button>
              )}
              {isPdfOrig && (
                <button
                  type="button"
                  onClick={() => setViewMode("pdf_embed")}
                  className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-medium transition-colors ${
                    viewMode === "pdf_embed"
                      ? "bg-[var(--bg-surface)] text-[var(--accent)] shadow-2xs"
                      : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                  }`}
                >
                  <FileText className="h-3.5 w-3.5" />
                  <span>完整 PDF</span>
                </button>
              )}
              {isImageOrig && (
                <button
                  type="button"
                  onClick={() => setViewMode("image")}
                  className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-medium transition-colors ${
                    viewMode === "image"
                      ? "bg-[var(--bg-surface)] text-[var(--accent)] shadow-2xs"
                      : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                  }`}
                >
                  <ImageIcon className="h-3.5 w-3.5" />
                  <span>原图</span>
                </button>
              )}
              {isAxureOrig && (
                <button
                  type="button"
                  onClick={() => setViewMode("axure")}
                  className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-medium transition-colors ${
                    viewMode === "axure"
                      ? "bg-[var(--bg-surface)] text-[var(--accent)] shadow-2xs"
                      : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                  }`}
                >
                  <Layers className="h-3.5 w-3.5" />
                  <span>原型图</span>
                </button>
              )}
              {isOfficeOrig && (
                <button
                  type="button"
                  onClick={() => setViewMode("office")}
                  className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-medium transition-colors ${
                    viewMode === "office"
                      ? "bg-[var(--bg-surface)] text-[var(--accent)] shadow-2xs"
                      : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                  }`}
                >
                  <FileSpreadsheet className="h-3.5 w-3.5" />
                  <span>结构化 Office</span>
                </button>
              )}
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
                <span>{isPdfOrig || isImageOrig || isAxureOrig ? "提取文本" : "渲染视图"}</span>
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
                <span>行号原文</span>
              </button>
            </div>

            {resp?.can_open_native && (
              <button
                type="button"
                disabled={openingNative}
                onClick={() => void handleOpenNative()}
                title="使用系统默认程序打开原资料文件"
                className="inline-flex items-center gap-1 rounded-lg border border-[var(--accent)]/40 bg-[var(--accent-soft)] px-2.5 py-1.5 text-[11px] font-semibold text-[var(--accent)] hover:bg-[var(--accent)]/15 disabled:opacity-45"
              >
                <FolderOpen className="h-3.5 w-3.5" />
                <span>{openingNative ? "打开中..." : "打开原文件"}</span>
              </button>
            )}

            <button
              type="button"
              disabled={!rawText && !(viewMode === "pdf_page" && pdfPageText)}
              onClick={handleCopy}
              className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--ink-secondary)] hover:border-[var(--border-strong)] hover:text-[var(--ink-primary)] disabled:opacity-45"
            >
              {copied ? <Check className="h-3.5 w-3.5 text-emerald-500" /> : <Copy className="h-3.5 w-3.5" />}
              <span>{copied ? "已复制" : "复制文本"}</span>
            </button>

            <button
              type="button"
              disabled={loading}
              onClick={() =>
                void loadContent({
                  source: activeSource,
                  heading: activeHeading,
                  startLine: rangeStart,
                  endLine: rangeEnd,
                  page: pageNum,
                })
              }
              className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[11px] font-medium text-[var(--ink-secondary)] hover:border-[var(--border-strong)] hover:text-[var(--ink-primary)] disabled:opacity-45"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
              <span>刷新</span>
            </button>
          </div>
        </div>

        {/* Navigation / Range / Zoom Controls */}
        <div className="mx-auto mt-2.5 flex max-w-6xl flex-wrap items-center justify-between gap-2 border-t border-[var(--border-subtle)] pt-2 text-[11px]">
          <div className="flex flex-wrap items-center gap-2">
            {isPaged ? (
              <>
                <button
                  type="button"
                  disabled={loading || pdfPageLoading || currentPdfPage <= 0}
                  onClick={() => setPageNum(Math.max(0, currentPdfPage - 1))}
                  className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2.5 py-1 font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] disabled:opacity-40"
                >
                  <ChevronLeft className="h-3.5 w-3.5" />
                  <span>上一页</span>
                </button>
                <form
                  className="inline-flex items-center gap-1"
                  onSubmit={(e) => {
                    e.preventDefault();
                    const n = Number(pdfPageJumpInput);
                    if (Number.isFinite(n) && n >= 1) {
                      const maxP = totalPages ? Math.min(n, totalPages) : n;
                      setPageNum(Math.max(0, Math.floor(maxP) - 1));
                    }
                  }}
                >
                  <span className="text-[var(--ink-muted)]">第</span>
                  <input
                    type="number"
                    min={1}
                    max={totalPages || undefined}
                    value={pdfPageJumpInput}
                    onChange={(e) => setPdfPageJumpInput(e.target.value)}
                    className="w-12 rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-1.5 py-0.5 text-center font-mono text-[11px]"
                  />
                  <span className="text-[var(--ink-muted)]">
                    {totalPages ? `/ ${totalPages} 页` : "页"}
                  </span>
                </form>
                <button
                  type="button"
                  disabled={
                    loading ||
                    pdfPageLoading ||
                    (totalPages !== null && currentPdfPage + 1 >= totalPages)
                  }
                  onClick={() => setPageNum(currentPdfPage + 1)}
                  className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2.5 py-1 font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] disabled:opacity-40"
                >
                  <span>下一页</span>
                  <ChevronRight className="h-3.5 w-3.5" />
                </button>
              </>
            ) : resp?.truncated ? (
              <>
                <button
                  type="button"
                  disabled={loading || (resp?.start_line ?? rangeStart ?? 1) <= 1}
                  onClick={expandUp}
                  className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2.5 py-1 font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] disabled:opacity-40"
                >
                  向上扩展 80 行
                </button>
                <button
                  type="button"
                  disabled={loading}
                  onClick={expandDown}
                  className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2.5 py-1 font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] disabled:opacity-40"
                >
                  向下扩展 80 行
                </button>
              </>
            ) : null}

            {(docSplit.hasHighlight || !isAtInitial) && (
              <button
                type="button"
                disabled={loading}
                onClick={scrollToCitation}
                className="inline-flex items-center gap-1 rounded-lg border border-[var(--accent)]/40 bg-[var(--accent-soft)] px-2.5 py-1 font-medium text-[var(--accent)] hover:bg-[var(--accent)]/15 disabled:opacity-40"
              >
                {docSplit.hasHighlight ? <MapPin className="h-3 w-3" /> : <RotateCcw className="h-3 w-3" />}
                <span>定位到引用出处</span>
              </button>
            )}
          </div>

          {(viewMode === "pdf_page" || viewMode === "image") && (
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                onClick={() => setZoomPct((z) => Math.max(50, z - 25))}
                title="缩小"
                className="rounded-md border border-[var(--border-default)] bg-[var(--bg-subtle)] p-1 text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
              >
                <ZoomOut className="h-3.5 w-3.5" />
              </button>
              <button
                type="button"
                onClick={() => setZoomPct(100)}
                title="重置为 100%"
                className="min-w-11 rounded-md border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2 py-0.5 text-center font-mono text-[10.5px] text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
              >
                {zoomPct}%
              </button>
              <button
                type="button"
                onClick={() => setZoomPct((z) => Math.min(200, z + 25))}
                title="放大"
                className="rounded-md border border-[var(--border-default)] bg-[var(--bg-subtle)] p-1 text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
              >
                <ZoomIn className="h-3.5 w-3.5" />
              </button>
            </div>
          )}
        </div>

        {/* Native open feedback or Wiki Origin Sources Strip */}
        {(openNativeMsg || mergedOriginSources.length > 0) && (
          <div className="mx-auto mt-2 flex max-w-6xl flex-wrap items-center justify-between gap-2 border-t border-[var(--border-subtle)] pt-2 text-[11px]">
            {mergedOriginSources.length > 0 ? (
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="font-semibold text-[var(--ink-secondary)]">关联原资料文件：</span>
                {mergedOriginSources.map((orig) => (
                  <button
                    key={orig}
                    type="button"
                    title={`点击切换查看原资料：${orig}`}
                    onClick={() => switchToSource(orig, false)}
                    className="inline-flex max-w-[280px] items-center gap-1 truncate rounded-md border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2 py-0.5 font-mono text-[10.5px] text-[var(--ink-primary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                  >
                    <FileText className="h-3 w-3 shrink-0 text-[var(--accent)]" />
                    <span className="truncate">{orig}</span>
                  </button>
                ))}
              </div>
            ) : (
              <span />
            )}
            {openNativeMsg && (
              <span
                className={`rounded-md px-2 py-0.5 text-[11px] font-medium ${
                  openNativeMsg.ok
                    ? "bg-emerald-500/12 text-emerald-700 dark:text-emerald-300"
                    : "bg-rose-500/12 text-rose-700 dark:text-rose-300"
                }`}
              >
                {openNativeMsg.text}
              </span>
            )}
          </div>
        )}
      </header>

      {/* Scrollable Document Body */}
      <main className="flex-1 overflow-y-auto px-5 py-4">
        <div className={`mx-auto space-y-3 ${viewMode === "axure" && isAxureOrig ? "max-w-[1440px]" : "max-w-6xl"}`}>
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
              <span>正在加载原资料...</span>
            </div>
          ) : resp?.status !== "ok" ? (
            <div className="space-y-2 rounded-2xl border border-rose-200 bg-rose-50/80 p-5 text-xs text-rose-800 dark:border-rose-800 dark:bg-rose-950/35 dark:text-rose-200">
              <div className="flex items-center gap-2 font-semibold">
                <AlertCircle className="h-4 w-4" />
                <span>无法读取原文</span>
              </div>
              <p className="leading-relaxed">{resp?.error || "当前权限或网络状态不允许重读原文"}</p>
            </div>
          ) : viewMode === "pdf_page" ? (
            <div className="space-y-3">
              <div className="flex min-h-[420px] items-start justify-center overflow-auto rounded-2xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4 shadow-2xs">
                {pdfPageLoading ? (
                  <div className="flex items-center gap-2 py-20 text-xs text-[var(--ink-muted)]">
                    <Loader2 className="h-4 w-4 animate-spin text-[var(--accent)]" />
                    <span>正在渲染 PDF 第 {currentPdfPage + 1} 页...</span>
                  </div>
                ) : pdfPageError ? (
                  <div className="space-y-2 py-12 text-center text-xs text-rose-600 dark:text-rose-400">
                    <div>{pdfPageError}</div>
                    <button
                      type="button"
                      onClick={() => setViewMode("pdf_embed")}
                      className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-3 py-1 text-[var(--ink-primary)] hover:border-[var(--accent)]"
                    >
                      切换到完整 PDF 预览
                    </button>
                  </div>
                ) : pdfPageUrl ? (
                  <img
                    src={pdfPageUrl}
                    alt={`${activeSource} 第 ${currentPdfPage + 1} 页`}
                    style={{ width: `${zoomPct}%`, maxWidth: zoomPct <= 100 ? "820px" : "none" }}
                    className="rounded-lg border border-[var(--border-default)] bg-white shadow-md"
                  />
                ) : null}
              </div>

              {pdfPageText && (
                <details className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] px-4 py-2.5 text-xs">
                  <summary className="cursor-pointer font-semibold text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]">
                    第 {currentPdfPage + 1} 页提取文本（便于复制核对）
                  </summary>
                  <pre className="mt-2 max-h-72 overflow-y-auto whitespace-pre-wrap font-mono text-[11px] leading-relaxed text-[var(--ink-primary)]">
                    {pdfPageText}
                  </pre>
                </details>
              )}
            </div>
          ) : viewMode === "pdf_embed" ? (
            <div className="rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-2 shadow-2xs">
              {sourceFileLoading ? (
                <div className="flex items-center justify-center gap-2 py-20 text-xs text-[var(--ink-muted)]">
                  <Loader2 className="h-4 w-4 animate-spin text-[var(--accent)]" />
                  <span>正在加载完整 PDF 文件...</span>
                </div>
              ) : sourceFileError ? (
                <div className="p-6 text-center text-xs text-rose-600 dark:text-rose-400">
                  {sourceFileError}
                </div>
              ) : sourceFileUrl ? (
                <iframe
                  key={`${sourceFileUrl}#page=${currentPdfPage + 1}`}
                  src={`${sourceFileUrl}#page=${currentPdfPage + 1}`}
                  title={activeSource}
                  className="h-[calc(100vh-190px)] w-full rounded-xl border border-[var(--border-subtle)] bg-white"
                />
              ) : null}
            </div>
          ) : viewMode === "image" ? (
            <div className="flex min-h-[420px] items-center justify-center overflow-auto rounded-2xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4 shadow-2xs">
              {sourceFileLoading ? (
                <div className="flex items-center gap-2 py-20 text-xs text-[var(--ink-muted)]">
                  <Loader2 className="h-4 w-4 animate-spin text-[var(--accent)]" />
                  <span>正在加载原图...</span>
                </div>
              ) : sourceFileError ? (
                <div className="text-xs text-rose-600 dark:text-rose-400">{sourceFileError}</div>
              ) : sourceFileUrl ? (
                <img
                  src={sourceFileUrl}
                  alt={activeSource}
                  style={{ width: `${zoomPct}%`, maxWidth: zoomPct <= 100 ? "960px" : "none" }}
                  className="rounded-lg border border-[var(--border-default)] bg-white shadow-md"
                />
              ) : null}
            </div>
          ) : viewMode === "office" ? (
            <div className="space-y-3 rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-5 shadow-2xs">
              {officeLoading ? (
                <div className="flex items-center justify-center gap-2 py-16 text-xs text-[var(--ink-muted)]">
                  <Loader2 className="h-4 w-4 animate-spin text-[var(--accent)]" />
                  <span>正在解析 Office 文档结构...</span>
                </div>
              ) : officeError ? (
                <div className="rounded-xl border border-rose-200 bg-rose-50/80 p-4 text-xs text-rose-800 dark:border-rose-800 dark:bg-rose-950/35 dark:text-rose-200">
                  {officeError}
                </div>
              ) : officePreview ? (
                <div className="space-y-3">
                  {officePageUrls.length > 0 && (
                    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-subtle)] pb-2.5 text-xs">
                      <div className="inline-flex rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] p-0.5">
                        <button
                          type="button"
                          onClick={() => setOfficeSubMode("pages")}
                          className={`rounded-md px-2.5 py-1 text-[11px] font-medium ${
                            officeSubMode === "pages"
                              ? "bg-[var(--bg-surface)] text-[var(--accent)] shadow-2xs"
                              : "text-[var(--ink-secondary)]"
                          }`}
                        >
                          页面图 ({officePageUrls.length})
                        </button>
                        <button
                          type="button"
                          onClick={() => setOfficeSubMode("structured")}
                          className={`rounded-md px-2.5 py-1 text-[11px] font-medium ${
                            officeSubMode === "structured"
                              ? "bg-[var(--bg-surface)] text-[var(--accent)] shadow-2xs"
                              : "text-[var(--ink-secondary)]"
                          }`}
                        >
                          结构化内容
                        </button>
                      </div>
                      {officeSubMode === "pages" && (
                        <div className="flex items-center gap-1.5 text-[11px]">
                          <button
                            type="button"
                            disabled={officePageIdx <= 0}
                            onClick={() => setOfficePageIdx((i) => Math.max(0, i - 1))}
                            className="rounded border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2 py-0.5 disabled:opacity-40"
                          >
                            上一页
                          </button>
                          <span className="font-mono">
                            第 {officePageIdx + 1} / {officePageUrls.length} 页
                          </span>
                          <button
                            type="button"
                            disabled={officePageIdx + 1 >= officePageUrls.length}
                            onClick={() =>
                              setOfficePageIdx((i) => Math.min(officePageUrls.length - 1, i + 1))
                            }
                            className="rounded border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2 py-0.5 disabled:opacity-40"
                          >
                            下一页
                          </button>
                        </div>
                      )}
                    </div>
                  )}

                  {officeSubMode === "pages" && officePageUrls.length > 0 ? (
                    <div className="flex justify-center overflow-auto rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4">
                      <img
                        src={officePageUrls[officePageIdx]}
                        alt={`${activeSource} 第 ${officePageIdx + 1} 页`}
                        className="max-h-[75vh] max-w-full rounded-lg border border-[var(--border-default)] bg-white shadow-md"
                      />
                    </div>
                  ) : officePreview.inspect ? (
                    <OfficeInspectStructuredView
                      inspect={officePreview.inspect}
                      degradedReason={officePreview.fallback_reason}
                      degradedMessage={officePreview.message}
                    />
                  ) : (
                    <div className="py-8 text-center text-xs text-[var(--ink-muted)]">
                      未能解析该 Office 文件结构，请使用「提取文本」或「打开原文件」查看。
                    </div>
                  )}
                </div>
              ) : null}
            </div>
          ) : viewMode === "axure" && isAxureOrig ? (
            <RpPrototypeViewer
              vaultId={initial.vaultId}
              source={activeSource}
              initialPageIdx={pageNum ?? resp?.resolved_page_num ?? initial.pageNum}
            />
          ) : viewMode === "rendered" ? (
            <div className="rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-5 shadow-2xs">
              {docSplit.frontmatter && (
                <details className="mb-3 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-3 py-2 text-[11px] text-[var(--ink-secondary)]">
                  <summary className="cursor-pointer font-medium text-[var(--ink-muted)] hover:text-[var(--ink-primary)]">
                    文档元信息（Frontmatter）
                  </summary>
                  <pre className="mt-2 overflow-x-auto whitespace-pre-wrap font-mono text-[11px] leading-relaxed text-[var(--ink-secondary)]">
                    {docSplit.frontmatter}
                  </pre>
                </details>
              )}
              {docSplit.hasHighlight ? (
                <div className="space-y-3">
                  {docSplit.before.trim() && (
                    <SafeMarkdownView
                      text={docSplit.before}
                      citations={[]}
                      suppressCitations
                      onClickCitation={() => {}}
                    />
                  )}
                  <div
                    ref={highlightRef}
                    className="rounded-xl border-2 border-amber-400/80 bg-amber-50/70 p-3.5 shadow-xs dark:border-amber-500/60 dark:bg-amber-950/30"
                  >
                    <div className="mb-2 inline-flex items-center gap-1 rounded bg-amber-500/15 px-2 py-0.5 font-mono text-[10.5px] font-bold text-amber-800 dark:text-amber-300">
                      <MapPin className="h-3 w-3" />
                      <span>
                        引用出处（L{hlStart}
                        {hlEnd && hlEnd > (hlStart || 0) ? `-L${hlEnd}` : ""}）
                      </span>
                    </div>
                    <SafeMarkdownView
                      text={docSplit.highlighted}
                      citations={[]}
                      suppressCitations
                      onClickCitation={() => {}}
                    />
                  </div>
                  {docSplit.after.trim() && (
                    <SafeMarkdownView
                      text={docSplit.after}
                      citations={[]}
                      suppressCitations
                      onClickCitation={() => {}}
                    />
                  )}
                </div>
              ) : docSplit.before.trim() ? (
                <SafeMarkdownView
                  text={docSplit.before}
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
              {rawFrontmatterLines.length > 0 && (
                <details className="mb-3 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-3 py-2 text-[11px] text-[var(--ink-secondary)]">
                  <summary className="cursor-pointer font-medium text-[var(--ink-muted)] hover:text-[var(--ink-primary)]">
                    文档元信息（L1-L{rawFrontmatterLines.length}）
                  </summary>
                  <div className="mt-2 space-y-0.5 font-mono text-[11px] leading-relaxed">
                    {rawFrontmatterLines.map((ln, idx) => (
                      <div key={`fm-${idx}`} className="flex gap-3">
                        <span className="w-10 shrink-0 select-none text-right text-[10px] text-[var(--ink-muted)]">
                          {displayStartLine + idx}
                        </span>
                        <span className="min-w-0 flex-1 whitespace-pre-wrap break-words text-[var(--ink-secondary)]">
                          {ln || " "}
                        </span>
                      </div>
                    ))}
                  </div>
                </details>
              )}
              <div className="space-y-0.5 font-mono text-[12px] leading-relaxed">
                {rawBodyLines.map((ln, idx) => {
                  const lineNo = docSplit.bodyStartLine + idx;
                  const isHighlighted =
                    docSplit.hasHighlight &&
                    hlStart !== null &&
                    hlStart !== undefined &&
                    lineNo >= hlStart &&
                    lineNo <= (hlEnd ?? hlStart);
                  const isFirstHighlight = isHighlighted && lineNo === hlStart;
                  return (
                    <div
                      key={`raw-${lineNo}`}
                      ref={isFirstHighlight ? highlightRef : undefined}
                      className={`flex gap-3 rounded px-1 ${
                        isHighlighted
                          ? "border-l-3 border-amber-500 bg-amber-100/80 dark:bg-amber-900/35"
                          : "hover:bg-[var(--bg-subtle)]/70"
                      }`}
                    >
                      <span
                        className={`w-12 shrink-0 select-none text-right text-[11px] ${
                          isHighlighted
                            ? "font-bold text-amber-800 dark:text-amber-300"
                            : "text-[var(--ink-muted)]"
                        }`}
                      >
                        {lineNo}
                      </span>
                      <span className="min-w-0 flex-1 whitespace-pre-wrap break-words text-[var(--ink-primary)]">
                        {ln || " "}
                      </span>
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </div>
      </main>
    </div>
  );
};
