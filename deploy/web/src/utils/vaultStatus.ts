import type { VaultInfo } from "../types";

export type VaultSidebarInput = Pick<
  VaultInfo,
  | "id"
  | "kind"
  | "ready"
  | "remote_uid"
  | "source_available"
  | "wiki_docs"
  | "uncompiled_count"
  | "stale_count"
  | "unsynced_count"
  | "unsynced_sample"
  | "online_error"
  | "sources_path"
  | "path"
  | "gateway_url"
>;

export interface VaultSidebarStatus {
  subtitle: string;
  title: string;
  hasUnsynced: boolean;
  isError: boolean;
  unsyncedCount: number;
  pendingCount: number;
  unsyncedTooltip?: string;
}

/**
 * Format a tooltip listing unsynced raw-source file samples and overflow count.
 */
export function formatUnsyncedTooltip(
  sample?: string[],
  count?: number,
): string | undefined {
  const cleanSample = (sample || []).map((s) => s.trim()).filter(Boolean);
  const total = Math.max(count || 0, cleanSample.length);
  if (total <= 0) {
    return undefined;
  }
  if (cleanSample.length === 0) {
    return `发现 ${total} 项未同步变更，点击同步更新索引`;
  }
  const lines = [`未同步变更（${total} 项）：`, ...cleanSample];
  if (total > cleanSample.length) {
    lines.push(`…另有 ${total - cleanSample.length} 项未列出`);
  }
  return lines.join("\n");
}

/**
 * Compute sidebar subtitle, visual tone, and hover tooltip for a vault item.
 */
export function getVaultSidebarStatus(v: VaultSidebarInput): VaultSidebarStatus {
  const isRemote = v.kind === "remote";
  const unsyncedCount = Math.max(0, v.unsynced_count || 0);
  const pendingCount = Math.max(0, (v.uncompiled_count || 0) + (v.stale_count || 0));
  const unsyncedTooltip = !isRemote
    ? formatUnsyncedTooltip(v.unsynced_sample, unsyncedCount)
    : undefined;

  if (isRemote) {
    const subtitle = v.ready
      ? v.remote_uid
        ? `共享 · ${v.remote_uid}`
        : "共享 · 已连接"
      : "连接异常 / 已离线";
    const title = !v.ready
      ? v.online_error || `无法连接 ${v.gateway_url || v.id}`
      : v.gateway_url || v.id;
    return {
      subtitle,
      title,
      hasUnsynced: false,
      isError: !v.ready,
      unsyncedCount: 0,
      pendingCount: 0,
    };
  }

  const baseTitle = v.sources_path || v.path || v.id;
  if (v.source_available === false) {
    return {
      subtitle: "源目录离线",
      title: unsyncedTooltip ? `${unsyncedTooltip}\n目录：${baseTitle}` : baseTitle,
      hasUnsynced: unsyncedCount > 0,
      isError: true,
      unsyncedCount,
      pendingCount,
      unsyncedTooltip,
    };
  }

  let subtitle: string;
  if (unsyncedCount > 0 && pendingCount > 0) {
    subtitle = `待同步 ${unsyncedCount} · 待整理 ${pendingCount}`;
  } else if (unsyncedCount > 0) {
    subtitle = `待同步 ${unsyncedCount} 项`;
  } else if (pendingCount > 0) {
    subtitle = `待整理 ${pendingCount} 篇`;
  } else {
    subtitle = `已整理 ${v.wiki_docs} 篇`;
  }

  const title = unsyncedTooltip
    ? `${unsyncedTooltip}\n目录：${baseTitle}`
    : baseTitle;

  return {
    subtitle,
    title,
    hasUnsynced: unsyncedCount > 0,
    isError: false,
    unsyncedCount,
    pendingCount,
    unsyncedTooltip,
  };
}

/**
 * Compute status subtitle for the active vault's AI summary metric card.
 */
export function getVaultSummaryStatusText(
  v: Pick<VaultInfo, "uncompiled_count" | "cluster_count" | "unsynced_count">,
): { text: string; tone: "muted" | "amber" } {
  const uncompiled = Math.max(0, v.uncompiled_count || 0);
  const unsynced = Math.max(0, v.unsynced_count || 0);
  const clusters = v.cluster_count ?? 0;

  if (uncompiled > 0) {
    const text =
      clusters > 0 && clusters < uncompiled
        ? `${uncompiled} 份待整理 → 归并 ${clusters} 篇`
        : `${uncompiled} 篇待整理`;
    return { text, tone: "muted" };
  }

  if (unsynced > 0) {
    return { text: `另有 ${unsynced} 项待同步`, tone: "amber" };
  }

  return { text: "已全部同步", tone: "muted" };
}
