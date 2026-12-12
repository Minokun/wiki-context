import React, { useEffect, useMemo, useRef, useState } from "react";
import { Image as ImageIcon, Maximize2, X } from "lucide-react";
import { api } from "../api/client";
import type { AgentCitation } from "../types";

interface VisualItem {
  key: string;
  vault_id: string;
  vault_name: string;
  source: string;
  asset: string;
  citation_n: number;
  heading?: string;
}

interface VisualAssetStripProps {
  citations: AgentCitation[];
  suppress?: boolean;
}

const MAX_STRIP_ASSETS = 6;

export const VisualAssetStrip: React.FC<VisualAssetStripProps> = ({ citations, suppress }) => {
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
        if (seen.has(key)) continue;
        seen.add(key);
        out.push({
          key,
          vault_id: cit.vault_id,
          vault_name: cit.vault_name || cit.vault_id,
          source: cit.source,
          asset,
          citation_n: cit.n,
          heading: cit.heading,
        });
        if (out.length >= MAX_STRIP_ASSETS) return out;
      }
    }
    return out;
  }, [citations, suppress]);

  const itemsKey = useMemo(() => items.map((it) => it.key).join("\n"), [items]);
  const itemsRef = useRef<VisualItem[]>(items);
  itemsRef.current = items;

  const [urls, setUrls] = useState<Record<string, string>>({});
  const [failed, setFailed] = useState<Record<string, boolean>>({});
  const [lightboxItem, setLightboxItem] = useState<VisualItem | null>(null);
  const dlgRef = useRef<HTMLDialogElement | null>(null);

  useEffect(() => {
    const curItems = itemsRef.current;
    if (curItems.length === 0) {
      setUrls({});
      setFailed({});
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
  }, [itemsKey]);

  useEffect(() => {
    const dlg = dlgRef.current;
    if (!dlg) return;
    if (lightboxItem) {
      if (!dlg.open) dlg.showModal();
    } else if (dlg.open) {
      dlg.close();
    }
  }, [lightboxItem]);

  if (items.length === 0) return null;
  const visibleItems = items.filter((it) => !failed[it.key]);
  if (visibleItems.length === 0) return null;

  return (
    <div className="space-y-1.5 pt-1">
      <div className="flex items-center gap-1.5 text-[11px] font-semibold text-[var(--ink-secondary)]">
        <ImageIcon className="h-3.5 w-3.5 text-[var(--accent)]" />
        <span>关联原图（{visibleItems.length}）</span>
      </div>
      <div className="flex flex-wrap gap-2">
        {visibleItems.map((item) => {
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
            <div className="flex items-center justify-between gap-3 border-b border-[var(--border-subtle)] px-4 py-2.5 text-xs">
              <div className="flex min-w-0 items-center gap-2">
                <span className="shrink-0 rounded bg-[var(--accent-soft)] px-1.5 py-0.5 font-mono text-[11px] font-bold text-[var(--accent)]">
                  [{lightboxItem.citation_n}]
                </span>
                <span className="truncate font-semibold">{lightboxItem.source}</span>
                <span className="shrink-0 font-mono text-[11px] text-[var(--ink-muted)]">
                  {lightboxItem.asset}
                </span>
              </div>
              <button
                type="button"
                aria-label="关闭原图预览"
                onClick={() => setLightboxItem(null)}
                className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="flex flex-1 items-center justify-center overflow-auto bg-black/5 p-4 dark:bg-black/30">
              <img
                src={urls[lightboxItem.key]}
                alt={lightboxItem.asset}
                className="max-h-[76vh] max-w-[86vw] rounded-lg object-contain shadow-md"
              />
            </div>
          </div>
        )}
      </dialog>
    </div>
  );
};
