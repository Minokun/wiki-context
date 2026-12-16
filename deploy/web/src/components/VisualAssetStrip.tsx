import React, { useEffect, useMemo, useRef, useState } from "react";
import { ExternalLink, Image as ImageIcon, Maximize2, X, ZoomIn, ZoomOut } from "lucide-react";
import { api } from "../api/client";
import { openCitationViewerWindow } from "../platform/adapter";
import type { AgentCitation } from "../types";

interface VisualItem {
  key: string;
  vault_id: string;
  vault_name: string;
  source: string;
  asset: string;
  citation_n: number;
  heading?: string;
  page_num?: number | null;
  line_start?: number | null;
  line_end?: number | null;
}

interface VisualAssetStripProps {
  citations: AgentCitation[];
  suppress?: boolean;
  excludeKeys?: ReadonlySet<string>;
  onJumpToCitation?: (cit: AgentCitation) => void;
}

const DEFAULT_COLLAPSED_ASSETS = 6;

export const VisualAssetStrip: React.FC<VisualAssetStripProps> = ({
  citations,
  suppress,
  excludeKeys,
  onJumpToCitation,
}) => {
  const items = useMemo<VisualItem[]>(() => {
    if (suppress) return [];
    const out: VisualItem[] = [];
    const seen = new Set<string>();
    for (const cit of citations || []) {
      if (cit.layer === "memory" || !cit.source || cit.source.startsWith("补充/")) continue;
      const assets = Array.isArray(cit.visual_assets) ? cit.visual_assets : [];
      for (const rawAsset of assets) {
        const asset = String(rawAsset || "").trim();
        if (!asset) continue;
        const key = `${cit.vault_id}::${cit.source}::${asset}`;
        if (seen.has(key) || (excludeKeys && excludeKeys.has(key))) continue;
        seen.add(key);
        out.push({
          key,
          vault_id: cit.vault_id,
          vault_name: cit.vault_name || cit.vault_id,
          source: cit.source,
          asset,
          citation_n: cit.n,
          heading: cit.heading,
          page_num: cit.page_num ?? null,
          line_start: cit.line_start ?? null,
          line_end: cit.line_end ?? null,
        });
      }
    }
    return out;
  }, [citations, suppress, excludeKeys]);

  const itemsKey = useMemo(() => items.map((it) => it.key).join("\n"), [items]);
  const itemsRef = useRef<VisualItem[]>(items);
  itemsRef.current = items;

  const [urls, setUrls] = useState<Record<string, string>>({});
  const [failed, setFailed] = useState<Record<string, boolean>>({});
  const [expanded, setExpanded] = useState(false);
  const [lightboxItem, setLightboxItem] = useState<VisualItem | null>(null);
  const [zoomPct, setZoomPct] = useState(100);
  const dlgRef = useRef<HTMLDialogElement | null>(null);
  const hasInline = Boolean(excludeKeys && excludeKeys.size > 0);
  const shouldFetch = !hasInline || expanded;

  useEffect(() => {
    const curItems = itemsRef.current;
    if (curItems.length === 0) {
      setUrls({});
      setFailed({});
      return;
    }
    if (!shouldFetch) {
      return;
    }
    const ctrl = new AbortController();
    const createdUrls: string[] = [];
    let active = true;

    void Promise.all(
      curItems.map(async (item) => {
        try {
          const blobUrl = await api.fetchAssistantVisualAssetBlobUrl(
            item.vault_id,
            item.source,
            item.asset,
            ctrl.signal,
          );
          if (!active) {
            URL.revokeObjectURL(blobUrl);
            return;
          }
          createdUrls.push(blobUrl);
          setUrls((prev) => ({ ...prev, [item.key]: blobUrl }));
        } catch {
          if (!active) return;
          setFailed((prev) => ({ ...prev, [item.key]: true }));
        }
      }),
    );

    return () => {
      active = false;
      ctrl.abort();
      setUrls((prev) => {
        const next: Record<string, string> = {};
        const keySet = new Set(curItems.map((it) => it.key));
        for (const [k, v] of Object.entries(prev)) {
          if (!keySet.has(k)) next[k] = v;
        }
        return next;
      });
      for (const u of createdUrls) {
        URL.revokeObjectURL(u);
      }
    };
  }, [itemsKey, shouldFetch]);

  useEffect(() => {
    const dlg = dlgRef.current;
    if (!dlg) return;
    if (lightboxItem) {
      setZoomPct(100);
      if (!dlg.open) dlg.showModal();
    } else if (dlg.open) {
      dlg.close();
    }
  }, [lightboxItem]);

  if (items.length === 0) return null;
  const visibleItems = items.filter((it) => !failed[it.key]);
  if (visibleItems.length === 0) return null;

  if (hasInline && !expanded) {
    return (
      <div className="pt-1">
        <button
          type="button"
          onClick={() => setExpanded(true)}
          className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1 text-[11px] font-medium text-[var(--ink-secondary)] transition-colors hover:border-[var(--accent)] hover:text-[var(--accent)]"
        >
          <ImageIcon className="h-3.5 w-3.5 text-[var(--accent)]" />
          <span>查看其他关联原图（{visibleItems.length}）</span>
        </button>
      </div>
    );
  }

  const displayedItems = expanded
    ? visibleItems
    : visibleItems.slice(0, DEFAULT_COLLAPSED_ASSETS);
  const hiddenCount = Math.max(0, visibleItems.length - displayedItems.length);

  const handleJumpOrigin = (item: VisualItem) => {
    setLightboxItem(null);
    const matched = citations.find(
      (c) => c.vault_id === item.vault_id && c.source === item.source && c.n === item.citation_n,
    );
    if (matched && onJumpToCitation) {
      onJumpToCitation(matched);
      return;
    }
    void openCitationViewerWindow({
      vault_id: item.vault_id,
      vault_name: item.vault_name,
      source: item.source,
      heading: item.heading,
      page_num: item.page_num ?? null,
      line_start: item.line_start ?? null,
      line_end: item.line_end ?? null,
      n: item.citation_n,
    });
  };

  return (
    <div className="space-y-1.5 pt-1">
      <div className="flex items-center justify-between gap-2 text-[11px] font-semibold text-[var(--ink-secondary)]">
        <div className="flex items-center gap-1.5">
          <ImageIcon className="h-3.5 w-3.5 text-[var(--accent)]" />
          <span>
            {excludeKeys && excludeKeys.size > 0
              ? `其他关联原图（${visibleItems.length}）`
              : `关联原图（${visibleItems.length}）`}
          </span>
        </div>
        {(hasInline || visibleItems.length > DEFAULT_COLLAPSED_ASSETS) && (
          <button
            type="button"
            onClick={() => setExpanded((v) => !v)}
            className="text-[11px] font-semibold text-[var(--accent)] hover:underline"
          >
            {expanded ? "收起原图" : `+${hiddenCount} 展开全部`}
          </button>
        )}
      </div>
      <div className="flex flex-wrap gap-2">
        {displayedItems.map((item) => {
          const blobUrl = urls[item.key];
          const shortName = item.source.split("/").pop() || item.source;
          return (
            <button
              key={item.key}
              type="button"
              disabled={!blobUrl}
              onClick={() => blobUrl && setLightboxItem(item)}
              title={`[${item.citation_n}] ${item.source} · ${item.asset}`}
              className="group relative flex w-36 flex-col overflow-hidden rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] text-left transition-all hover:border-[var(--accent)] hover:shadow-sm disabled:cursor-wait"
            >
              <div className="relative flex h-24 w-full items-center justify-center overflow-hidden bg-[var(--bg-muted)]/60">
                {blobUrl ? (
                  <>
                    <img
                      src={blobUrl}
                      alt={`${shortName} - ${item.asset}`}
                      className="h-full w-full object-cover transition-transform duration-200 group-hover:scale-105"
                    />
                    <span className="absolute right-1.5 top-1.5 rounded-md bg-black/55 p-1 text-white opacity-0 transition-opacity group-hover:opacity-100">
                      <Maximize2 className="h-3 w-3" />
                    </span>
                  </>
                ) : (
                  <div className="h-full w-full animate-pulse bg-[var(--bg-muted)]" />
                )}
                <span className="absolute left-1.5 top-1.5 rounded bg-black/65 px-1.5 py-0.5 font-mono text-[10px] font-bold text-white">
                  [{item.citation_n}]
                </span>
              </div>
              <div className="truncate px-2 py-1 text-[10.5px] text-[var(--ink-secondary)]">
                {shortName}
              </div>
            </button>
          );
        })}
        {hiddenCount > 0 && (
          <button
            type="button"
            onClick={() => setExpanded(true)}
            className="flex h-[120px] w-28 flex-col items-center justify-center gap-1 rounded-xl border border-dashed border-[var(--border-strong)] bg-[var(--bg-subtle)] text-xs font-semibold text-[var(--accent)] hover:border-[var(--accent)] hover:bg-[var(--accent-soft)]/40"
          >
            <span className="font-mono text-sm font-bold">+{hiddenCount}</span>
            <span className="text-[11px]">展开全部</span>
          </button>
        )}
      </div>

      <dialog
        ref={dlgRef}
        onCancel={(e) => {
          e.preventDefault();
          setLightboxItem(null);
        }}
        onClick={(e) => {
          if (e.target === dlgRef.current) setLightboxItem(null);
        }}
        className="m-auto max-h-[90vh] max-w-[92vw] overflow-hidden rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-0 text-[var(--ink-primary)] shadow-2xl backdrop:bg-black/70"
      >
        {lightboxItem && urls[lightboxItem.key] && (
          <div className="flex max-h-[90vh] flex-col">
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--border-subtle)] px-4 py-2.5 text-xs">
              <div className="flex min-w-0 items-center gap-2">
                <span className="shrink-0 rounded bg-[var(--accent-soft)] px-1.5 py-0.5 font-mono text-[11px] font-bold text-[var(--accent)]">
                  [{lightboxItem.citation_n}]
                </span>
                <span className="truncate font-semibold">{lightboxItem.source}</span>
                <span className="shrink-0 font-mono text-[11px] text-[var(--ink-muted)]">
                  {lightboxItem.asset}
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
                  onClick={() => handleJumpOrigin(lightboxItem)}
                  className="inline-flex items-center gap-1 rounded-md border border-[var(--accent)]/40 bg-[var(--accent-soft)] px-2 py-1 text-[11px] font-semibold text-[var(--accent)] hover:bg-[var(--accent)]/15"
                >
                  <ExternalLink className="h-3 w-3" />
                  <span>跳转原文页</span>
                </button>
                <button
                  type="button"
                  aria-label="关闭原图预览"
                  onClick={() => setLightboxItem(null)}
                  className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
            </div>
            <div className="flex flex-1 items-center justify-center overflow-auto bg-black/5 p-4 dark:bg-black/30">
              <img
                src={urls[lightboxItem.key]}
                alt={lightboxItem.asset}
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
    </div>
  );
};
