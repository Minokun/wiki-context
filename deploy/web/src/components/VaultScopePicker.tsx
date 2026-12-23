import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { BookOpen, Check, ChevronDown, Edit3, Globe, Lock, Search, X } from "lucide-react";
import type { AssistantVaultAuth } from "../types";
import {
  canSelectSingleVault,
  formatVaultRoutingTooltip,
  formatVaultScopeSummary,
  isVaultSensitivePool,
  pickCompatibleSelectAllVaults,
  shouldCollapseVaultScope,
  type VaultPoolEntry,
  type VaultPoolSelectionState,
} from "../utils/assistantPoolRules";

export interface VaultScopeItem {
  id: string;
  info: AssistantVaultAuth;
}

export interface VaultScopePickerProps {
  authorizedVaultItems: VaultScopeItem[];
  setupNeededVaultItems: VaultScopeItem[];
  poolEntries: VaultPoolEntry[];
  poolSelection: VaultPoolSelectionState;
  selectedVaultIds: string[];
  isPersistedConv: boolean;
  isIncognito: boolean;
  togglingVid: string;
  onToggleVault: (id: string) => void;
  onSelectVaultIdsDirectly: (ids: string[]) => void;
  onToggleEnableVault: (id: string, enable: boolean) => void;
  onOpenRemoteModal: (payload: {
    mode: "confirm" | "description";
    vaultId: string;
    vaultName: string;
    initialDesc: string;
  }) => void;
}

function sameIdSet(a: string[], b: string[]): boolean {
  if (a.length !== b.length) return false;
  const setB = new Set(b);
  return a.every((id) => setB.has(id));
}

function matchesVaultQuery(item: VaultScopeItem, rawQuery: string): boolean {
  const q = rawQuery.trim().toLowerCase();
  if (!q) return true;
  const haystack = [
    item.id,
    item.info.name || "",
    item.info.manual_description || "",
    item.info.domain_profile?.domain || "",
    ...(item.info.domain_profile?.entity_hints || []),
  ]
    .join(" ")
    .toLowerCase();
  return haystack.includes(q);
}

export const VaultScopePicker: React.FC<VaultScopePickerProps> = ({
  authorizedVaultItems,
  setupNeededVaultItems,
  poolEntries,
  poolSelection,
  selectedVaultIds,
  isPersistedConv,
  isIncognito,
  togglingVid,
  onToggleVault,
  onSelectVaultIdsDirectly,
  onToggleEnableVault,
  onOpenRemoteModal,
}) => {
  const rawId = useId();
  const safeId = rawId.replace(/[^a-zA-Z0-9_-]/g, "");
  const panelId = `vault-scope-panel-${safeId}`;
  const anchorName = `--vault-scope-${safeId}`;

  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const panelRef = useRef<HTMLDivElement | null>(null);
  const searchInputRef = useRef<HTMLInputElement | null>(null);

  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [fallbackStyle, setFallbackStyle] = useState<React.CSSProperties | undefined>(undefined);

  const supportsPopover = useMemo(
    () => typeof HTMLElement !== "undefined" && "popover" in HTMLElement.prototype,
    [],
  );
  const supportsAnchorArea = useMemo(
    () =>
      typeof CSS !== "undefined" &&
      typeof CSS.supports === "function" &&
      CSS.supports("position-area: block-start span-inline-end"),
    [],
  );

  const allItemsForCollapse = useMemo(
    () =>
      [...authorizedVaultItems, ...setupNeededVaultItems].map((x) => ({
        name: x.info.name || x.id,
      })),
    [authorizedVaultItems, setupNeededVaultItems],
  );
  const collapsed = useMemo(
    () => shouldCollapseVaultScope(allItemsForCollapse),
    [allItemsForCollapse],
  );

  const entryById = useMemo(() => {
    const map = new Map<string, VaultPoolEntry>();
    for (const e of poolEntries) map.set(e.id, e);
    return map;
  }, [poolEntries]);

  const defaultAllIds = useMemo(
    () => pickCompatibleSelectAllVaults(poolEntries, { isPersistedConversation: isPersistedConv }),
    [poolEntries, isPersistedConv],
  );

  const isAllDefaultSelected = useMemo(
    () => defaultAllIds.length > 0 && sameIdSet(selectedVaultIds, defaultAllIds),
    [selectedVaultIds, defaultAllIds],
  );

  const summary = useMemo(
    () =>
      formatVaultScopeSummary({
        authorized: authorizedVaultItems.map((x) => ({ id: x.id, name: x.info.name || x.id })),
        selectedIds: selectedVaultIds,
        setupNeededCount: setupNeededVaultItems.length,
      }),
    [authorizedVaultItems, selectedVaultIds, setupNeededVaultItems.length],
  );

  const hasSelectedProbing = useMemo(
    () =>
      authorizedVaultItems.some(
        ({ id, info }) => selectedVaultIds.includes(id) && info.probe_pending && info.boot_eligible,
      ),
    [authorizedVaultItems, selectedVaultIds],
  );

  const selectedNamesTooltip = useMemo(() => {
    if (selectedVaultIds.length === 0) return "当前未选择任何知识库，点击展开选择";
    const nameMap = new Map(authorizedVaultItems.map((x) => [x.id, x.info.name || x.id]));
    const names = selectedVaultIds.map((id) => nameMap.get(id) || id);
    const preview = names.slice(0, 8).join("、");
    return names.length > 8 ? `已选（${names.length}）：${preview} 等` : `已选（${names.length}）：${preview}`;
  }, [authorizedVaultItems, selectedVaultIds]);

  const closePopover = useCallback(() => {
    const panel = panelRef.current as (HTMLDivElement & { hidePopover?: () => void }) | null;
    if (supportsPopover && panel) {
      try {
        if (panel.matches(":popover-open")) {
          panel.hidePopover?.();
        }
      } catch {
        // ignore if already closed
      }
    }
    setOpen(false);
    setQuery("");
  }, [supportsPopover]);

  const updateFallbackPosition = useCallback(() => {
    const trigger = triggerRef.current;
    if (!trigger || supportsAnchorArea) {
      setFallbackStyle(undefined);
      return;
    }
    const rect = trigger.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const panelWidth = Math.min(420, vw - 32);
    const left = Math.max(12, Math.min(rect.left, vw - panelWidth - 12));
    const spaceAbove = rect.top - 16;
    const spaceBelow = vh - rect.bottom - 16;
    if (spaceAbove >= 220 || spaceAbove >= spaceBelow) {
      setFallbackStyle({
        position: "fixed",
        inset: "auto",
        margin: 0,
        left: `${left}px`,
        bottom: `${Math.max(12, vh - rect.top + 8)}px`,
        maxHeight: `${Math.max(180, Math.min(460, spaceAbove))}px`,
      });
    } else {
      setFallbackStyle({
        position: "fixed",
        inset: "auto",
        margin: 0,
        left: `${left}px`,
        top: `${Math.max(12, rect.bottom + 8)}px`,
        maxHeight: `${Math.max(180, Math.min(460, spaceBelow))}px`,
      });
    }
  }, [supportsAnchorArea]);

  // Sync open state with native Popover API toggle events.
  useEffect(() => {
    if (!collapsed || !supportsPopover) return;
    const panel = panelRef.current;
    if (!panel) return;
    const onToggle = (ev: Event) => {
      const nextOpen = (ev as ToggleEvent).newState === "open";
      setOpen(nextOpen);
      if (nextOpen) {
        updateFallbackPosition();
      } else {
        setQuery("");
      }
    };
    panel.addEventListener("toggle", onToggle);
    return () => {
      panel.removeEventListener("toggle", onToggle);
    };
  }, [collapsed, supportsPopover, updateFallbackPosition]);

  // Legacy fallback (no native Popover API): Escape & outside pointerdown dismissal.
  useEffect(() => {
    if (!collapsed || supportsPopover || !open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        setOpen(false);
        setQuery("");
        triggerRef.current?.focus();
      }
    };
    const onPointerDown = (e: PointerEvent) => {
      const target = e.target as Node | null;
      if (!target) return;
      if (panelRef.current?.contains(target) || triggerRef.current?.contains(target)) return;
      setOpen(false);
      setQuery("");
    };
    document.addEventListener("keydown", onKeyDown);
    document.addEventListener("pointerdown", onPointerDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      document.removeEventListener("pointerdown", onPointerDown);
    };
  }, [collapsed, supportsPopover, open]);

  // Keep fallback position aligned when resizing while open.
  useEffect(() => {
    if (!open || supportsAnchorArea) return;
    updateFallbackPosition();
    window.addEventListener("resize", updateFallbackPosition);
    window.addEventListener("scroll", updateFallbackPosition, true);
    return () => {
      window.removeEventListener("resize", updateFallbackPosition);
      window.removeEventListener("scroll", updateFallbackPosition, true);
    };
  }, [open, supportsAnchorArea, updateFallbackPosition]);

  // Close popover if vault count drops back to inline mode.
  useEffect(() => {
    if (!collapsed && open) {
      setOpen(false);
      setQuery("");
    }
  }, [collapsed, open]);

  const filteredAuthorized = useMemo(
    () => authorizedVaultItems.filter((item) => matchesVaultQuery(item, query)),
    [authorizedVaultItems, query],
  );
  const filteredSetup = useMemo(
    () => setupNeededVaultItems.filter((item) => matchesVaultQuery(item, query)),
    [setupNeededVaultItems, query],
  );

  // Small vault sets (<= 4 short names) stay inline exactly as before.
  if (!collapsed) {
    return (
      <>
        <span className="text-[11px] font-semibold text-[var(--ink-muted)]">检索范围：</span>
        {authorizedVaultItems.map(({ id, info }) => {
          const selected = selectedVaultIds.includes(id);
          const pState = poolSelection.perVault[id];
          const disabled = Boolean(pState?.disabled);
          const entry = entryById.get(id);
          const isSensPool = entry ? isVaultSensitivePool(entry) : Boolean(info.sensitive);
          return (
            <button
              key={id}
              type="button"
              disabled={disabled}
              title={disabled ? pState?.disabledReason : formatVaultRoutingTooltip({ id, ...info })}
              onClick={() => onToggleVault(id)}
              className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition-colors ${
                selected
                  ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                  : disabled
                    ? "cursor-not-allowed border-[var(--border-subtle)] bg-[var(--bg-muted)]/60 text-[var(--ink-muted)] opacity-60"
                    : "border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-secondary)] hover:border-[var(--border-strong)]"
              }`}
            >
              {info.kind === "remote" && <Globe className="h-3 w-3 shrink-0" />}
              {isSensPool && <Lock className="h-3 w-3 shrink-0 text-amber-600" />}
              <span>{info.name || id}</span>
              {info.probe_pending && info.boot_eligible && (
                <span className="rounded bg-amber-500/15 px-1 text-[10px] text-amber-700 dark:text-amber-300">
                  正在探测远端网关…
                </span>
              )}
              {info.kind === "remote" && (
                <span
                  role="button"
                  tabIndex={0}
                  title="查看远端画像 / 编辑补充描述"
                  onClick={(e) => {
                    e.stopPropagation();
                    onOpenRemoteModal({
                      mode: "description",
                      vaultId: id,
                      vaultName: info.name || id,
                      initialDesc: info.manual_description || "",
                    });
                  }}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.stopPropagation();
                      e.preventDefault();
                      onOpenRemoteModal({
                        mode: "description",
                        vaultId: id,
                        vaultName: info.name || id,
                        initialDesc: info.manual_description || "",
                      });
                    }
                  }}
                  className="ml-0.5 rounded p-0.5 text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
                >
                  <Edit3 className="h-2.5 w-2.5" />
                </span>
              )}
            </button>
          );
        })}

        {setupNeededVaultItems.map(({ id, info }) => {
          const isForbid = info.llm_egress === "forbid";
          const canConfirm = Boolean(info.needs_undeclared_confirm && !info.blocked_reason?.includes("回环"));
          const canEnable = Boolean(!isForbid && (!info.blocked_reason || info.needs_reconfirm));
          return (
            <div
              key={id}
              className="inline-flex items-center gap-1 rounded-full border border-dashed border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-0.5 text-[11px] text-[var(--ink-muted)]"
            >
              <span>{info.name || id}</span>
              {isForbid ? (
                <span className="text-[10px] text-rose-500">禁止大模型</span>
              ) : canConfirm ? (
                <button
                  type="button"
                  onClick={() =>
                    onOpenRemoteModal({
                      mode: "confirm",
                      vaultId: id,
                      vaultName: info.name || id,
                      initialDesc: info.manual_description || "",
                    })
                  }
                  className="font-semibold text-[var(--accent)] hover:underline"
                >
                  确认启用
                </button>
              ) : canEnable ? (
                <button
                  type="button"
                  disabled={togglingVid === id}
                  onClick={() => onToggleEnableVault(id, true)}
                  className="font-semibold text-[var(--accent)] hover:underline disabled:opacity-50"
                >
                  {togglingVid === id ? "..." : "开启"}
                </button>
              ) : info.kind === "remote" && info.disconnected ? (
                <span
                  className="text-[10px] font-medium text-slate-500 dark:text-slate-400"
                  title={info.blocked_reason || "远程知识库已手动断开"}
                >
                  已断开
                </span>
              ) : info.kind === "remote" && info.access_revoked ? (
                <span
                  className="text-[10px] font-semibold text-amber-700 dark:text-amber-300"
                  title={info.online_error || info.blocked_reason || "服务端已收回访问权限"}
                >
                  权限已收回
                </span>
              ) : (
                <span
                  className={`text-[10px] ${info.kind === "remote" && info.online === false ? "font-semibold text-rose-500" : ""}`}
                  title={info.online_error || info.blocked_reason}
                >
                  {info.kind === "remote" && info.online === false ? "离线" : "受限"}
                </span>
              )}
            </div>
          );
        })}
      </>
    );
  }

  const triggerToneClass =
    summary.tone === "empty"
      ? "border-amber-400/70 bg-amber-50/70 text-amber-800 dark:border-amber-700 dark:bg-amber-950/35 dark:text-amber-200"
      : summary.tone === "setup"
        ? "border-dashed border-[var(--border-strong)] bg-[var(--bg-surface)] text-[var(--ink-secondary)]"
        : open
          ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
          : "border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-primary)] hover:border-[var(--accent)]";

  const showResetAll =
    authorizedVaultItems.length > 1 &&
    selectedVaultIds.length > 0 &&
    defaultAllIds.length > 0 &&
    !isAllDefaultSelected &&
    selectedVaultIds.length < defaultAllIds.length;

  const anchorTriggerStyle = supportsAnchorArea
    ? ({ anchorName } as React.CSSProperties)
    : undefined;
  const anchorPanelStyle: React.CSSProperties | undefined = supportsAnchorArea
    ? ({ positionAnchor: anchorName } as React.CSSProperties)
    : fallbackStyle;

  const popoverAttrs = supportsPopover ? ({ popover: "auto" } as Record<string, string>) : {};
  const triggerPopoverAttrs = supportsPopover
    ? ({ popoverTarget: panelId } as Record<string, string>)
    : {
        onClick: () => {
          setOpen((prev) => {
            const next = !prev;
            if (!next) setQuery("");
            return next;
          });
        },
      };

  return (
    <div className="inline-flex min-w-0 max-w-full items-center gap-1.5">
      <button
        ref={triggerRef}
        type="button"
        aria-expanded={open}
        aria-controls={panelId}
        title={selectedNamesTooltip}
        style={anchorTriggerStyle}
        {...triggerPopoverAttrs}
        className={`inline-flex min-w-0 max-w-full items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition-colors ${triggerToneClass}`}
      >
        {isIncognito ? (
          <Lock className="h-3 w-3 shrink-0 text-amber-600" />
        ) : (
          <BookOpen
            className={`h-3 w-3 shrink-0 ${
              summary.tone === "empty"
                ? "text-amber-600 dark:text-amber-300"
                : summary.tone === "setup"
                  ? "text-[var(--ink-muted)]"
                  : "text-[var(--accent)]"
            }`}
          />
        )}
        <span className="shrink-0 text-[var(--ink-muted)]">检索范围：</span>
        <span className="max-w-[180px] truncate font-semibold sm:max-w-[220px]">
          {summary.label}
        </span>
        {summary.countBadge && (
          <span
            className={`shrink-0 rounded-full px-1.5 py-px font-mono text-[10px] font-semibold ${
              summary.tone === "empty"
                ? "bg-amber-500/15 text-amber-700 dark:text-amber-300"
                : "bg-[var(--accent-soft)] text-[var(--accent)]"
            }`}
          >
            {summary.countBadge}
          </span>
        )}
        {setupNeededVaultItems.length > 0 && authorizedVaultItems.length > 0 && (
          <span className="shrink-0 rounded-full bg-[var(--bg-muted)] px-1.5 py-px text-[10px] font-medium text-[var(--ink-muted)]">
            +{setupNeededVaultItems.length} 待开启
          </span>
        )}
        {hasSelectedProbing && (
          <span className="shrink-0 rounded bg-amber-500/15 px-1 text-[10px] text-amber-700 dark:text-amber-300">
            探测中…
          </span>
        )}
        <ChevronDown
          className={`h-3 w-3 shrink-0 text-[var(--ink-muted)] transition-transform duration-150 ${
            open ? "rotate-180 text-[var(--accent)]" : ""
          }`}
        />
      </button>

      {showResetAll && (
        <button
          type="button"
          onClick={() => onSelectVaultIdsDirectly(defaultAllIds)}
          className="shrink-0 rounded-full border border-transparent px-1.5 py-0.5 text-[11px] font-medium text-[var(--accent)] transition-colors hover:border-[var(--accent)]/30 hover:bg-[var(--accent-soft)]/60"
        >
          恢复全部
        </button>
      )}

      <div
        id={panelId}
        ref={panelRef}
        aria-label="选择检索知识库"
        hidden={supportsPopover ? undefined : !open}
        style={anchorPanelStyle}
        {...popoverAttrs}
        className="vault-scope-popover z-50 w-[min(420px,calc(100vw-2rem))] overflow-hidden rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-primary)] shadow-2xl"
      >
        {/* Header */}
        <div className="flex items-center justify-between gap-2 border-b border-[var(--border-subtle)] px-3.5 py-2.5">
          <div className="flex items-center gap-2 text-xs">
            <span className="font-bold text-[var(--ink-primary)]">检索范围</span>
            <span className="rounded-full bg-[var(--bg-subtle)] px-2 py-0.5 font-mono text-[10.5px] font-semibold text-[var(--ink-secondary)]">
              已选 {selectedVaultIds.length} / {authorizedVaultItems.length}
            </span>
          </div>
          <div className="flex items-center gap-1.5 text-[11px]">
            <button
              type="button"
              disabled={defaultAllIds.length === 0 || isAllDefaultSelected}
              onClick={() => onSelectVaultIdsDirectly(defaultAllIds)}
              className="rounded-md px-2 py-0.5 font-semibold text-[var(--accent)] hover:bg-[var(--accent-soft)]/70 disabled:cursor-not-allowed disabled:text-[var(--ink-muted)] disabled:hover:bg-transparent"
            >
              全选
            </button>
            <button
              type="button"
              disabled={selectedVaultIds.length === 0}
              onClick={() => onSelectVaultIdsDirectly([])}
              className="rounded-md px-2 py-0.5 font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] disabled:cursor-not-allowed disabled:text-[var(--ink-muted)] disabled:hover:bg-transparent"
            >
              清空
            </button>
          </div>
        </div>

        {/* Search */}
        <div className="border-b border-[var(--border-subtle)] px-3 py-2">
          <div className="flex items-center gap-2 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2.5 py-1.5 focus-within:border-[var(--accent)]">
            <Search className="h-3.5 w-3.5 shrink-0 text-[var(--ink-muted)]" />
            <input
              ref={searchInputRef}
              type="text"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="搜索知识库名称或简介..."
              className="w-full min-w-0 bg-transparent text-xs text-[var(--ink-primary)] placeholder:text-[var(--ink-muted)] focus:outline-none"
            />
            {query && (
              <button
                type="button"
                aria-label="清空搜索"
                onClick={() => {
                  setQuery("");
                  searchInputRef.current?.focus();
                }}
                className="rounded p-0.5 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
              >
                <X className="h-3 w-3" />
              </button>
            )}
          </div>
        </div>

        {/* Vault list */}
        <div className="max-h-72 overflow-y-auto px-2 py-2">
          {filteredAuthorized.length === 0 && filteredSetup.length === 0 ? (
            <div className="px-3 py-6 text-center text-xs text-[var(--ink-muted)]">
              未找到匹配「{query.trim()}」的知识库
            </div>
          ) : (
            <div className="space-y-2">
              {filteredAuthorized.length > 0 && (
                <div className="space-y-0.5">
                  {filteredAuthorized.map(({ id, info }) => {
                    const selected = selectedVaultIds.includes(id);
                    const pState = poolSelection.perVault[id];
                    const disabled = Boolean(pState?.disabled);
                    const entry = entryById.get(id);
                    const isSensPool = entry ? isVaultSensitivePool(entry) : Boolean(info.sensitive);
                    const canSolo =
                      canSelectSingleVault(poolEntries, id, {
                        isPersistedConversation: isPersistedConv,
                      }) && !(selectedVaultIds.length === 1 && selectedVaultIds[0] === id);

                    return (
                      <div
                        key={id}
                        className={`group flex items-start gap-1.5 rounded-xl px-2 py-1.5 transition-colors ${
                          selected
                            ? "bg-[var(--accent-soft)]/55 hover:bg-[var(--accent-soft)]/80"
                            : "hover:bg-[var(--bg-subtle)]"
                        }`}
                      >
                        <button
                          type="button"
                          disabled={disabled}
                          title={
                            disabled
                              ? pState?.disabledReason
                              : formatVaultRoutingTooltip({ id, ...info })
                          }
                          onClick={() => onToggleVault(id)}
                          className="flex min-w-0 flex-1 items-start gap-2 text-left disabled:cursor-not-allowed disabled:opacity-55"
                        >
                          <span
                            className={`mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded border transition-colors ${
                              selected
                                ? "border-[var(--accent)] bg-[var(--accent)] text-white"
                                : "border-[var(--border-strong)] bg-[var(--bg-surface)]"
                            }`}
                          >
                            {selected && <Check className="h-2.5 w-2.5" strokeWidth={3} />}
                          </span>
                          <span className="min-w-0 flex-1">
                            <span className="flex flex-wrap items-center gap-1 text-xs font-medium leading-snug text-[var(--ink-primary)]">
                              {info.kind === "remote" && (
                                <Globe className="h-3 w-3 shrink-0 text-cyan-600 dark:text-cyan-400" />
                              )}
                              {isSensPool && (
                                <Lock className="h-3 w-3 shrink-0 text-amber-600" />
                              )}
                              <span className="line-clamp-2 break-words">{info.name || id}</span>
                              {info.probe_pending && info.boot_eligible && (
                                <span className="rounded bg-amber-500/15 px-1 text-[10px] text-amber-700 dark:text-amber-300">
                                  正在探测远端网关…
                                </span>
                              )}
                            </span>
                            {(info.manual_description || info.domain_profile?.domain) && (
                              <span className="mt-0.5 block truncate text-[10.5px] text-[var(--ink-muted)]">
                                {info.manual_description || info.domain_profile?.domain}
                              </span>
                            )}
                          </span>
                        </button>

                        <div className="flex shrink-0 items-center gap-1 pt-0.5">
                          {canSolo && (
                            <button
                              type="button"
                              onClick={() => onSelectVaultIdsDirectly([id])}
                              className="rounded-md px-1.5 py-0.5 text-[10.5px] font-semibold text-[var(--accent)] opacity-0 transition-opacity hover:bg-[var(--accent-soft)] focus-visible:opacity-100 group-hover:opacity-100 group-focus-within:opacity-100"
                            >
                              只选此库
                            </button>
                          )}
                          {info.kind === "remote" && (
                            <button
                              type="button"
                              title="查看远端画像 / 编辑补充描述"
                              onClick={() => {
                                closePopover();
                                onOpenRemoteModal({
                                  mode: "description",
                                  vaultId: id,
                                  vaultName: info.name || id,
                                  initialDesc: info.manual_description || "",
                                });
                              }}
                              className="rounded-md p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
                            >
                              <Edit3 className="h-3 w-3" />
                            </button>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}

              {filteredSetup.length > 0 && (
                <div className="space-y-1 border-t border-[var(--border-subtle)] pt-2">
                  <div className="px-2 text-[10.5px] font-semibold text-[var(--ink-muted)]">
                    未开启 / 受限 ({filteredSetup.length})
                  </div>
                  {filteredSetup.map(({ id, info }) => {
                    const isForbid = info.llm_egress === "forbid";
                    const canConfirm = Boolean(
                      info.needs_undeclared_confirm && !info.blocked_reason?.includes("回环"),
                    );
                    const canEnable = Boolean(
                      !isForbid && (!info.blocked_reason || info.needs_reconfirm),
                    );
                    return (
                      <div
                        key={id}
                        className="flex items-center justify-between gap-2 rounded-xl border border-dashed border-[var(--border-default)] bg-[var(--bg-subtle)]/60 px-2.5 py-1.5 text-xs"
                      >
                        <div className="flex min-w-0 items-center gap-1.5 text-[var(--ink-secondary)]">
                          {info.kind === "remote" && (
                            <Globe className="h-3 w-3 shrink-0 text-[var(--ink-muted)]" />
                          )}
                          <span className="truncate">{info.name || id}</span>
                        </div>
                        {isForbid ? (
                          <span className="shrink-0 text-[10.5px] font-medium text-rose-500">
                            禁止大模型
                          </span>
                        ) : canConfirm ? (
                          <button
                            type="button"
                            onClick={() => {
                              closePopover();
                              onOpenRemoteModal({
                                mode: "confirm",
                                vaultId: id,
                                vaultName: info.name || id,
                                initialDesc: info.manual_description || "",
                              });
                            }}
                            className="shrink-0 rounded-md px-1.5 py-0.5 text-[11px] font-semibold text-[var(--accent)] hover:bg-[var(--accent-soft)]"
                          >
                            确认启用
                          </button>
                        ) : canEnable ? (
                          <button
                            type="button"
                            disabled={togglingVid === id}
                            onClick={() => onToggleEnableVault(id, true)}
                            className="shrink-0 rounded-md px-1.5 py-0.5 text-[11px] font-semibold text-[var(--accent)] hover:bg-[var(--accent-soft)] disabled:opacity-50"
                          >
                            {togglingVid === id ? "..." : "开启"}
                          </button>
                        ) : info.kind === "remote" && info.disconnected ? (
                          <span
                            className="shrink-0 text-[10.5px] font-medium text-slate-500 dark:text-slate-400"
                            title={info.blocked_reason || "远程知识库已手动断开"}
                          >
                            已断开
                          </span>
                        ) : info.kind === "remote" && info.access_revoked ? (
                          <span
                            className="shrink-0 text-[10.5px] font-semibold text-amber-700 dark:text-amber-300"
                            title={info.online_error || info.blocked_reason || "服务端已收回访问权限"}
                          >
                            权限已收回
                          </span>
                        ) : (
                          <span
                            className={`shrink-0 text-[10.5px] ${
                              info.kind === "remote" && info.online === false
                                ? "font-semibold text-rose-500"
                                : "text-[var(--ink-muted)]"
                            }`}
                            title={info.online_error || info.blocked_reason}
                          >
                            {info.kind === "remote" && info.online === false ? "离线" : "受限"}
                          </span>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}
        </div>

        {/* Footer hint */}
        <div className="border-t border-[var(--border-subtle)] bg-[var(--bg-subtle)]/50 px-3.5 py-2 text-[10.5px] text-[var(--ink-muted)]">
          支持在输入框中输入 <span className="font-mono font-semibold text-[var(--ink-secondary)]">@库名</span> 快速指定单个知识库
        </div>
      </div>
    </div>
  );
};
