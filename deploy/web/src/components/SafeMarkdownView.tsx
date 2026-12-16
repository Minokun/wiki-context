import React, { Suspense, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertCircle,
  AlertTriangle,
  Check,
  Copy,
  ExternalLink,
  Flame,
  Info,
  Lightbulb,
  Maximize2,
  X,
  ZoomIn,
  ZoomOut,
} from "lucide-react";
import { api } from "../api/client";
import { copyToClipboard } from "../platform/adapter";
import type { AgentCitation } from "../types";
import {
  parseInlineTokens,
  parseMarkdownBlocks,
  type CalloutVariant,
  type InlineToken,
  type MarkdownBlock,
} from "../utils/assistantMarkdown";

const LazyMermaidBlock = React.lazy(() => import("./renderers/LazyMermaidBlock"));
const LazyChartBlock = React.lazy(() => import("./renderers/LazyChartBlock"));
const LazyMathBlock = React.lazy(() => import("./renderers/LazyMathBlock"));
const LazyDataTableBlock = React.lazy(() => import("./renderers/LazyDataTableBlock"));

export interface SafeMarkdownViewProps<
  T extends { n: number; source: string; vault_id?: string; vault_name?: string; visual_assets?: string[] } = AgentCitation,
> {
  text: string;
  citations: T[];
  suppressCitations?: boolean;
  streaming?: boolean;
  onClickCitation: (citation: T) => void;
}

const TASK_RE = /^\[( |x|X)\]\s+(.*)$/;

interface ErrorBoundaryProps {
  fallback: React.ReactNode;
  children: React.ReactNode;
}

interface ErrorBoundaryState {
  hasError: boolean;
}

class RendererErrorBoundary extends React.Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { hasError: false };

  static getDerivedStateFromError(): ErrorBoundaryState {
    return { hasError: true };
  }

  componentDidCatch(): void {
    // Fallback UI handles failed async chunk or renderer errors cleanly.
  }

  render() {
    if (this.state.hasError) {
      return this.props.fallback;
    }
    return this.props.children;
  }
}

const CodeBlockView: React.FC<{ lang: string; text: string }> = ({ lang, text }) => {
  const [copied, setCopied] = useState(false);

  const handleCopy = () => {
    void copyToClipboard(text).then((ok) => {
      if (ok) {
        setCopied(true);
        setTimeout(() => setCopied(false), 1500);
      }
    });
  };

  return (
    <div className="overflow-hidden rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)]">
      <div className="flex items-center justify-between border-b border-[var(--border-subtle)] bg-[var(--bg-muted)]/60 px-3 py-1 text-[10.5px] text-[var(--ink-muted)]">
        <span className="font-mono font-medium uppercase tracking-wide">{lang || "code"}</span>
        <button
          type="button"
          onClick={handleCopy}
          className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10.5px] text-[var(--ink-secondary)] hover:bg-[var(--bg-surface)] hover:text-[var(--ink-primary)]"
        >
          {copied ? <Check className="h-3 w-3 text-emerald-500" /> : <Copy className="h-3 w-3" />}
          <span>{copied ? "已复制" : "复制"}</span>
        </button>
      </div>
      <pre className="overflow-x-auto p-3 font-mono text-[12px] leading-relaxed text-[var(--ink-primary)]">
        <code>{text}</code>
      </pre>
    </div>
  );
};

interface ListTreeNode {
  kind: "ul" | "ol";
  text: string;
  originalIdx: number;
  children: ListTreeNode[];
}

function buildListTree(
  items: string[],
  indents: number[] | undefined,
  itemKinds: ("ul" | "ol")[] | undefined,
  rootKind: "ul" | "ol",
): ListTreeNode[] {
  const roots: ListTreeNode[] = [];
  const stack: { indent: number; node: ListTreeNode }[] = [];

  for (let i = 0; i < items.length; i += 1) {
    const indent = indents?.[i] ?? 0;
    const kind = itemKinds?.[i] ?? rootKind;
    const node: ListTreeNode = { kind, text: items[i], originalIdx: i, children: [] };

    while (stack.length > 0 && stack[stack.length - 1].indent >= indent) {
      stack.pop();
    }
    if (stack.length === 0) {
      roots.push(node);
    } else {
      stack[stack.length - 1].node.children.push(node);
    }
    stack.push({ indent, node });
  }
  return roots;
}

const CALLOUT_STYLES: Record<
  CalloutVariant,
  { label: string; border: string; bg: string; titleCls: string; Icon: React.FC<{ className?: string }> }
> = {
  note: {
    label: "Note",
    border: "border-blue-500/70",
    bg: "bg-blue-50/70 dark:bg-blue-950/30",
    titleCls: "text-blue-700 dark:text-blue-300",
    Icon: Info,
  },
  tip: {
    label: "Tip",
    border: "border-emerald-500/70",
    bg: "bg-emerald-50/70 dark:bg-emerald-950/30",
    titleCls: "text-emerald-700 dark:text-emerald-300",
    Icon: Lightbulb,
  },
  important: {
    label: "Important",
    border: "border-violet-500/70",
    bg: "bg-violet-50/70 dark:bg-violet-950/30",
    titleCls: "text-violet-700 dark:text-violet-300",
    Icon: AlertCircle,
  },
  warning: {
    label: "Warning",
    border: "border-amber-500/70",
    bg: "bg-amber-50/70 dark:bg-amber-950/30",
    titleCls: "text-amber-700 dark:text-amber-300",
    Icon: AlertTriangle,
  },
  caution: {
    label: "Caution",
    border: "border-rose-500/70",
    bg: "bg-rose-50/70 dark:bg-rose-950/30",
    titleCls: "text-rose-700 dark:text-rose-300",
    Icon: Flame,
  },
};

interface InlineVaultImageProps<
  T extends { n: number; source: string; vault_id?: string; vault_name?: string; visual_assets?: string[] },
> {
  alt: string;
  citation: T;
  asset: string;
  onClickCitation: (citation: T) => void;
}

function InlineVaultImage<
  T extends { n: number; source: string; vault_id?: string; vault_name?: string; visual_assets?: string[] },
>({ alt, citation, asset, onClickCitation }: InlineVaultImageProps<T>): React.ReactElement | null {
  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  const [lightboxOpen, setLightboxOpen] = useState(false);
  const [zoomPct, setZoomPct] = useState(100);
  const dlgRef = useRef<HTMLDialogElement | null>(null);

  const canFetch = Boolean(
    citation.vault_id &&
      citation.source &&
      !citation.source.startsWith("补充/") &&
      !(Array.isArray(citation.visual_assets) && citation.visual_assets.length === 0),
  );

  useEffect(() => {
    if (!canFetch || !citation.vault_id) {
      setFailed(true);
      setBlobUrl(null);
      return;
    }
    const ctrl = new AbortController();
    let active = true;
    let created = "";
    setFailed(false);
    setBlobUrl(null);

    void api
      .fetchAssistantVisualAssetBlobUrl(citation.vault_id, citation.source, asset, ctrl.signal)
      .then((url) => {
        if (!active) {
          URL.revokeObjectURL(url);
          return;
        }
        created = url;
        setBlobUrl(url);
      })
      .catch(() => {
        if (!active) return;
        setFailed(true);
      });

    return () => {
      active = false;
      ctrl.abort();
      if (created) {
        URL.revokeObjectURL(created);
      }
    };
  }, [canFetch, citation.vault_id, citation.source, asset]);

  useEffect(() => {
    const dlg = dlgRef.current;
    if (!dlg) return;
    if (lightboxOpen) {
      setZoomPct(100);
      if (!dlg.open) dlg.showModal();
    } else if (dlg.open) {
      dlg.close();
    }
  }, [lightboxOpen]);

  if (!canFetch || failed) {
    return null;
  }

  const caption = alt.trim() || asset;

  return (
    <span className="my-1.5 inline-flex max-w-full flex-col overflow-hidden rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] align-top shadow-2xs">
      <button
        type="button"
        disabled={!blobUrl}
        onClick={() => blobUrl && setLightboxOpen(true)}
        title={`[${citation.n}] ${citation.source} · ${asset}`}
        className="group relative flex min-h-24 min-w-44 max-w-sm items-center justify-center overflow-hidden bg-[var(--bg-muted)]/50 disabled:cursor-wait"
      >
        {blobUrl ? (
          <>
            <img
              src={blobUrl}
              alt={caption}
              className="max-h-60 w-auto max-w-full object-contain transition-transform duration-200 group-hover:scale-[1.02]"
            />
            <span className="absolute right-1.5 top-1.5 rounded-md bg-black/55 p-1 text-white opacity-0 transition-opacity group-hover:opacity-100">
              <Maximize2 className="h-3 w-3" />
            </span>
          </>
        ) : (
          <span className="h-28 w-44 animate-pulse bg-[var(--bg-muted)]" />
        )}
      </button>
      <span className="flex items-center justify-between gap-2 border-t border-[var(--border-subtle)] px-2.5 py-1 text-[11px] text-[var(--ink-secondary)]">
        <span className="truncate">{caption}</span>
        <button
          type="button"
          onClick={() => onClickCitation(citation)}
          title={`${citation.vault_name ? `${citation.vault_name} · ` : ""}${citation.source}`}
          className="shrink-0 rounded bg-[var(--accent-soft)] px-1 py-0.5 font-mono text-[10px] font-bold text-[var(--accent)] hover:underline"
        >
          [{citation.n}]
        </button>
      </span>
      <dialog
        ref={dlgRef}
        onCancel={(e) => {
          e.preventDefault();
          setLightboxOpen(false);
        }}
        onClick={(e) => {
          if (e.target === dlgRef.current) setLightboxOpen(false);
        }}
        className="m-auto max-h-[90vh] max-w-[92vw] overflow-hidden rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-0 text-[var(--ink-primary)] shadow-2xl backdrop:bg-black/70"
      >
        {lightboxOpen && blobUrl && (
          <div className="flex max-h-[90vh] flex-col">
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--border-subtle)] px-4 py-2.5 text-xs">
              <div className="flex min-w-0 items-center gap-2">
                <span className="shrink-0 rounded bg-[var(--accent-soft)] px-1.5 py-0.5 font-mono text-[11px] font-bold text-[var(--accent)]">
                  [{citation.n}]
                </span>
                <span className="truncate font-semibold">{caption}</span>
                <span className="shrink-0 font-mono text-[11px] text-[var(--ink-muted)]">
                  {asset}
                </span>
              </div>
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  title="缩小"
                  onClick={() => setZoomPct((z) => Math.max(50, z - 25))}
                  className="rounded-md border border-[var(--border-default)] bg-[var(--bg-subtle)] p-1 text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                >
                  <ZoomOut className="h-3.5 w-3.5" />
                </button>
                <button
                  type="button"
                  title="重置 100%"
                  onClick={() => setZoomPct(100)}
                  className="min-w-11 rounded-md border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2 py-0.5 text-center font-mono text-[10.5px] text-[var(--ink-secondary)]"
                >
                  {zoomPct}%
                </button>
                <button
                  type="button"
                  title="放大"
                  onClick={() => setZoomPct((z) => Math.min(250, z + 25))}
                  className="rounded-md border border-[var(--border-default)] bg-[var(--bg-subtle)] p-1 text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                >
                  <ZoomIn className="h-3.5 w-3.5" />
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setLightboxOpen(false);
                    onClickCitation(citation);
                  }}
                  className="inline-flex items-center gap-1 rounded-md border border-[var(--accent)]/40 bg-[var(--accent-soft)] px-2 py-1 text-[11px] font-semibold text-[var(--accent)] hover:bg-[var(--accent)]/15"
                >
                  <ExternalLink className="h-3 w-3" />
                  <span>跳转原文页</span>
                </button>
                <button
                  type="button"
                  aria-label="关闭原图预览"
                  onClick={() => setLightboxOpen(false)}
                  className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
            </div>
            <div className="flex flex-1 items-center justify-center overflow-auto bg-black/5 p-4 dark:bg-black/30">
              <img
                src={blobUrl}
                alt={caption}
                style={{
                  width: zoomPct === 100 ? undefined : `${zoomPct}%`,
                  maxHeight: zoomPct <= 100 ? "76vh" : "none",
                  maxWidth: zoomPct <= 100 ? "86vw" : "none",
                }}
                className="rounded-lg object-contain shadow-md"
              />
            </div>
          </div>
        )}
      </dialog>
    </span>
  );
}

export function SafeMarkdownView<
  T extends { n: number; source: string; vault_id?: string; vault_name?: string; visual_assets?: string[] } = AgentCitation,
>({
  text,
  citations,
  suppressCitations = false,
  streaming = false,
  onClickCitation,
}: SafeMarkdownViewProps<T>): React.ReactElement | null {
  const citeMap = useMemo(() => {
    const m = new Map<number, T>();
    if (!suppressCitations) {
      for (const c of citations) {
        if (Number.isInteger(c.n) && c.n > 0) {
          m.set(c.n, c);
        }
      }
    }
    return m;
  }, [citations, suppressCitations]);

  const validNums = useMemo(() => new Set<number>(citeMap.keys()), [citeMap]);
  const blocks = useMemo(() => parseMarkdownBlocks(text), [text]);

  const renderInline = (segment: string, keyPrefix: string, depth = 0): React.ReactNode => {
    if (depth >= 3) return segment;
    const tokens: InlineToken[] = parseInlineTokens(segment, validNums);
    return tokens.map((tok, idx) => {
      const k = `${keyPrefix}-${idx}`;
      if (tok.kind === "text") {
        return <React.Fragment key={k}>{tok.text}</React.Fragment>;
      }
      if (tok.kind === "code") {
        return (
          <code
            key={k}
            className="rounded bg-[var(--bg-muted)] px-1.5 py-0.5 font-mono text-[12px] text-[var(--ink-primary)]"
          >
            {tok.text}
          </code>
        );
      }
      if (tok.kind === "math_inline") {
        const inlineFallback = (
          <code className="rounded bg-[var(--bg-muted)] px-1 py-0.5 font-mono text-[12px] text-[var(--ink-primary)]">
            {`$${tok.text}$`}
          </code>
        );
        return (
          <RendererErrorBoundary key={k} fallback={inlineFallback}>
            <Suspense fallback={inlineFallback}>
              <LazyMathBlock tex={tok.text} displayMode={false} />
            </Suspense>
          </RendererErrorBoundary>
        );
      }
      if (tok.kind === "vault_image") {
        const cit = citeMap.get(tok.citationN);
        if (!cit) return null;
        return (
          <InlineVaultImage
            key={k}
            alt={tok.alt}
            citation={cit}
            asset={tok.asset}
            onClickCitation={onClickCitation}
          />
        );
      }
      if (tok.kind === "image") {
        return (
          <img
            key={k}
            src={tok.src}
            alt={tok.alt}
            loading="lazy"
            className="my-1.5 inline-block max-h-96 max-w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] object-contain"
          />
        );
      }
      if (tok.kind === "bold") {
        return (
          <strong key={k} className="font-semibold text-[var(--ink-primary)]">
            {renderInline(tok.text, `${k}-b`, depth + 1)}
          </strong>
        );
      }
      if (tok.kind === "italic") {
        return (
          <em key={k} className="italic">
            {renderInline(tok.text, `${k}-i`, depth + 1)}
          </em>
        );
      }
      if (tok.kind === "strike") {
        return (
          <del key={k} className="text-[var(--ink-muted)] line-through">
            {renderInline(tok.text, `${k}-s`, depth + 1)}
          </del>
        );
      }
      if (tok.kind === "link") {
        return (
          <a
            key={k}
            href={tok.href}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-0.5 font-medium text-[var(--accent)] underline decoration-[var(--accent)]/40 underline-offset-2 hover:decoration-[var(--accent)]"
          >
            <span>{renderInline(tok.label, `${k}-a`, depth + 1)}</span>
            <ExternalLink className="h-3 w-3 shrink-0" />
          </a>
        );
      }
      return (
        <span key={k} className="inline-flex items-center gap-0.5 align-baseline">
          {tok.nums.map((num, nIdx) => {
            const cit = citeMap.get(num);
            if (!cit) return null;
            return (
              <button
                key={`${k}-c-${nIdx}`}
                type="button"
                title={`定位引用 [${num}]：${cit.vault_name ? `${cit.vault_name} · ` : ""}${cit.source}`}
                onClick={() => onClickCitation(cit)}
                className="mx-0.5 inline-flex items-center rounded bg-[var(--accent-soft)] px-1.5 py-0.2 font-mono text-[11px] font-semibold text-[var(--accent)] hover:underline"
              >
                [{num}]
              </button>
            );
          })}
        </span>
      );
    });
  };

  const renderListItemContent = (item: string, keyPrefix: string) => {
    const taskMatch = item.match(TASK_RE);
    if (taskMatch) {
      const checked = taskMatch[1].toLowerCase() === "x";
      return (
        <span className="inline-flex items-start gap-1.5">
          <span
            aria-hidden="true"
            className={`mt-1 inline-flex h-3.5 w-3.5 shrink-0 items-center justify-center rounded border text-[9px] font-bold ${
              checked
                ? "border-[var(--accent)] bg-[var(--accent)] text-white"
                : "border-[var(--border-strong)] bg-[var(--bg-surface)] text-transparent"
            }`}
          >
            ✓
          </span>
          <span className={checked ? "text-[var(--ink-secondary)] line-through decoration-[var(--ink-muted)]/60" : ""}>
            {renderInline(taskMatch[2], keyPrefix)}
          </span>
        </span>
      );
    }
    return renderInline(item, keyPrefix);
  };

  const renderNestedList = (
    nodes: ListTreeNode[],
    listKind: "ul" | "ol",
    keyPrefix: string,
    listDepth: number,
    startNum: number,
    showCursorOnLast: boolean,
    cursorEl: React.ReactNode,
  ): React.ReactNode => {
    if (nodes.length === 0) return null;
    const ulMarker =
      listDepth === 0 ? "list-disc" : listDepth === 1 ? "list-[circle]" : "list-[square]";
    const olMarker =
      listDepth === 0 ? "list-decimal" : listDepth === 1 ? "list-[lower-alpha]" : "list-[lower-roman]";

    const renderChildren = (node: ListTreeNode, idx: number, isParentLast: boolean) => {
      if (node.children.length === 0) return null;
      // Group contiguous child runs by kind (ul vs ol)
      const groups: { kind: "ul" | "ol"; nodes: ListTreeNode[] }[] = [];
      for (const ch of node.children) {
        const last = groups[groups.length - 1];
        if (last && last.kind === ch.kind) {
          last.nodes.push(ch);
        } else {
          groups.push({ kind: ch.kind, nodes: [ch] });
        }
      }
      return (
        <div className="mt-1 space-y-1">
          {groups.map((grp, gIdx) =>
            renderNestedList(
              grp.nodes,
              grp.kind,
              `${keyPrefix}-${idx}-g${gIdx}`,
              listDepth + 1,
              1,
              isParentLast && gIdx === groups.length - 1,
              cursorEl,
            ),
          )}
        </div>
      );
    };

    const itemsEl = nodes.map((node, idx) => {
      const isLastNode = showCursorOnLast && idx === nodes.length - 1;
      const attachCursorHere = isLastNode && node.children.length === 0;
      return (
        <li key={`${keyPrefix}-${node.originalIdx}`} className="break-words">
          {renderListItemContent(node.text, `${keyPrefix}-${node.originalIdx}`)}
          {attachCursorHere && cursorEl}
          {renderChildren(node, idx, isLastNode)}
        </li>
      );
    });

    if (listKind === "ol") {
      return (
        <ol start={startNum} className={`${olMarker} space-y-1 pl-5`}>
          {itemsEl}
        </ol>
      );
    }
    return <ul className={`${ulMarker} space-y-1 pl-5`}>{itemsEl}</ul>;
  };

  if (blocks.length === 0) {
    return null;
  }

  const cursorEl = streaming ? (
    <span
      aria-hidden="true"
      className="ml-1 inline-block h-3.5 w-1.5 translate-y-0.5 animate-pulse rounded-xs bg-[var(--accent)]"
    />
  ) : null;

  const renderBlocks = (
    blockList: MarkdownBlock[],
    keyPrefix: string,
    allowCursor: boolean,
    blockDepth = 0,
  ): React.ReactNode =>
    blockList.map((blk, i) => {
      const isLast = allowCursor && i === blockList.length - 1;
      const key = `${keyPrefix}-${i}`;

      if (blk.kind === "code") {
        return <CodeBlockView key={key} lang={blk.lang} text={blk.text} />;
      }

      if (blk.kind === "mermaid") {
        const fallback = <CodeBlockView lang="mermaid" text={blk.text} />;
        return (
          <RendererErrorBoundary key={key} fallback={fallback}>
            <Suspense fallback={fallback}>
              <LazyMermaidBlock code={blk.text} closed={blk.closed ?? !streaming} />
            </Suspense>
          </RendererErrorBoundary>
        );
      }

      if (blk.kind === "chart") {
        const fallback = <CodeBlockView lang={blk.variant} text={blk.text} />;
        return (
          <RendererErrorBoundary key={key} fallback={fallback}>
            <Suspense fallback={fallback}>
              <LazyChartBlock spec={blk.text} variant={blk.variant} closed={blk.closed ?? !streaming} />
            </Suspense>
          </RendererErrorBoundary>
        );
      }

      if (blk.kind === "math") {
        const fallback = <CodeBlockView lang="latex" text={blk.text} />;
        return (
          <RendererErrorBoundary key={key} fallback={fallback}>
            <Suspense fallback={fallback}>
              <LazyMathBlock tex={blk.text} displayMode />
            </Suspense>
          </RendererErrorBoundary>
        );
      }

      if (blk.kind === "hr") {
        return <hr key={key} className="my-3 border-t border-[var(--border-default)]" />;
      }

      if (blk.kind === "heading") {
        const cls =
          blk.level === 1
            ? "border-b border-[var(--border-subtle)] pb-1 pt-1.5 text-[16px] font-bold"
            : blk.level === 2
              ? "pt-1.5 text-[15px] font-bold"
              : blk.level === 3
                ? "pt-1 text-[14px] font-semibold"
                : "pt-0.5 text-[13px] font-semibold";
        const HeadingTag = `h${blk.level}` as const;
        return (
          <HeadingTag key={key} id={blk.id} className={`${cls} scroll-mt-4 text-[var(--ink-primary)]`}>
            {renderInline(blk.text, `${key}-h`)}
            {isLast && cursorEl}
          </HeadingTag>
        );
      }

      if (blk.kind === "callout") {
        const style = CALLOUT_STYLES[blk.variant];
        const IconComp = style.Icon;
        const innerSrc = blk.lines.join("\n");
        const innerBlocks = blockDepth < 4 && innerSrc.trim() ? parseMarkdownBlocks(innerSrc) : [];
        return (
          <div
            key={key}
            className={`space-y-1.5 rounded-r-xl border-l-4 ${style.border} ${style.bg} px-3.5 py-2.5 text-xs`}
          >
            <div className={`flex items-center gap-1.5 font-semibold ${style.titleCls}`}>
              <IconComp className="h-3.5 w-3.5 shrink-0" />
              <span>{blk.title || style.label}</span>
            </div>
            {innerBlocks.length > 0 ? (
              <div className="space-y-1.5 text-[var(--ink-primary)]">
                {renderBlocks(innerBlocks, `${key}-co`, isLast, blockDepth + 1)}
              </div>
            ) : (
              blk.lines.length > 0 && (
                <div className="whitespace-pre-wrap break-words text-[var(--ink-secondary)]">
                  {renderInline(innerSrc, `${key}-cot`)}
                </div>
              )
            )}
          </div>
        );
      }

      if (blk.kind === "blockquote") {
        const innerSrc = blk.lines.join("\n");
        const innerBlocks = blockDepth < 4 && innerSrc.trim() ? parseMarkdownBlocks(innerSrc) : [];
        return (
          <blockquote
            key={key}
            className="space-y-1.5 rounded-r-lg border-l-3 border-[var(--accent)]/60 bg-[var(--bg-subtle)] px-3 py-2 text-xs text-[var(--ink-secondary)]"
          >
            {innerBlocks.length > 0
              ? renderBlocks(innerBlocks, `${key}-q`, isLast, blockDepth + 1)
              : blk.lines.map((ln, lIdx) => (
                  <div key={`${key}-ql-${lIdx}`} className="whitespace-pre-wrap break-words">
                    {renderInline(ln, `${key}-ql-${lIdx}`)}
                  </div>
                ))}
          </blockquote>
        );
      }

      if (blk.kind === "table") {
        const alignClass = (a: "left" | "center" | "right" | null) =>
          a === "center" ? "text-center" : a === "right" ? "text-right" : "text-left";
        const plainTableFallback = (
          <div className="overflow-x-auto rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)]">
            <table className="w-full border-collapse text-xs">
              <thead className="bg-[var(--bg-muted)]/70">
                <tr>
                  {blk.headers.map((h, hIdx) => (
                    <th
                      key={`${key}-th-${hIdx}`}
                      className={`border-b border-[var(--border-default)] px-3 py-2 font-semibold text-[var(--ink-primary)] ${alignClass(
                        blk.alignments[hIdx] ?? null,
                      )}`}
                    >
                      {renderInline(h, `${key}-th-${hIdx}`)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-subtle)]">
                {blk.rows.map((row, rIdx) => (
                  <tr key={`${key}-tr-${rIdx}`} className={rIdx % 2 === 1 ? "bg-[var(--bg-subtle)]/45" : ""}>
                    {row.map((cell, cIdx) => (
                      <td
                        key={`${key}-td-${rIdx}-${cIdx}`}
                        className={`px-3 py-1.5 align-top break-words text-[var(--ink-secondary)] ${alignClass(
                          blk.alignments[cIdx] ?? null,
                        )}`}
                      >
                        {renderInline(cell, `${key}-td-${rIdx}-${cIdx}`)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        );

        return (
          <RendererErrorBoundary key={key} fallback={plainTableFallback}>
            <Suspense fallback={plainTableFallback}>
              <LazyDataTableBlock
                headers={blk.headers}
                rows={blk.rows}
                alignments={blk.alignments}
                renderHeader={(raw, colIdx) => renderInline(raw, `${key}-lth-${colIdx}`)}
                renderCell={(raw, colIdx, rowIdx) => renderInline(raw, `${key}-ltd-${rowIdx}-${colIdx}`)}
              />
            </Suspense>
          </RendererErrorBoundary>
        );
      }

      if (blk.kind === "ul") {
        const tree = buildListTree(blk.items, blk.indents, blk.itemKinds, "ul");
        return (
          <React.Fragment key={key}>
            {renderNestedList(tree, "ul", `${key}-ul`, 0, 1, isLast, cursorEl)}
          </React.Fragment>
        );
      }

      if (blk.kind === "ol") {
        const tree = buildListTree(blk.items, blk.indents, blk.itemKinds, "ol");
        return (
          <React.Fragment key={key}>
            {renderNestedList(tree, "ol", `${key}-ol`, 0, blk.start, isLast, cursorEl)}
          </React.Fragment>
        );
      }

      const pTokens = parseInlineTokens(blk.text, validNums);
      const hasVaultImage = pTokens.some((t) => t.kind === "vault_image");
      if (hasVaultImage) {
        const onlyImagesAndMeta = pTokens.every(
          (t) =>
            t.kind === "vault_image" ||
            t.kind === "citation_group" ||
            (t.kind === "text" && !t.text.trim()),
        );
        return (
          <div
            key={key}
            className={
              onlyImagesAndMeta
                ? "my-1.5 flex flex-wrap items-start gap-2.5"
                : "whitespace-pre-wrap break-words"
            }
          >
            {renderInline(blk.text, `${key}-p`)}
            {isLast && cursorEl}
          </div>
        );
      }
      return (
        <p key={key} className="whitespace-pre-wrap break-words">
          {renderInline(blk.text, `${key}-p`)}
          {isLast && cursorEl}
        </p>
      );
    });

  return (
    <div className="space-y-2.5 text-[13px] leading-relaxed text-[var(--ink-primary)]">
      {renderBlocks(blocks, "blk", true, 0)}
    </div>
  );
}
