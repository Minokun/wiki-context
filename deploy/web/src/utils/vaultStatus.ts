import type { AsyncJobRecord, VaultInfo } from "../types";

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

export function formatSyncPhase(phase?: string): string {
  switch (phase) {
    case "starting":
      return "准备同步";
    case "listing":
      return "正在扫描远端目录";
    case "fetching":
    case "syncing":
      return "正在拉取远端文档";
    case "extracting":
      return "正在提取文档内容";
    case "extracting_visual":
      return "正在解析图片与图表";
    case "rebuilding_index":
      return "正在建立搜索索引";
    default:
      return "正在同步";
  }
}

export function formatSyncProgressLabel(
  job?: Pick<AsyncJobRecord, "status" | "progress"> | null,
): string {
  const prog = job?.progress;
  const phase = prog?.phase;
  const done = Math.max(0, prog?.done ?? prog?.processed ?? 0);
  const total = Math.max(0, prog?.total ?? 0);
  switch (phase) {
    case "listing":
      return done > 0 ? `扫描中 (${done})` : "扫描目录中";
    case "fetching":
    case "syncing":
      return total > 0 ? `拉取 ${done}/${total}` : "拉取中";
    case "extracting":
      return total > 0 ? `提取 ${done}/${total}` : "提取中";
    case "extracting_visual":
      return total > 0 ? `解析图表 ${done}/${total}` : "解析图表中";
    case "rebuilding_index":
      return "建索引中";
    default:
      return "正在同步";
  }
}

/**
 * Compute sidebar subtitle, visual tone, and hover tooltip for a vault item.
 */
export function getVaultSidebarStatus(
  v: VaultSidebarInput,
  syncJob?: Pick<AsyncJobRecord, "status" | "progress"> | null,
): VaultSidebarStatus {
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
  if (syncJob?.status === "running") {
    const phaseText = formatSyncPhase(syncJob.progress?.phase);
    const current = (syncJob.progress?.current || "").trim();
    return {
      subtitle: phaseText,
      title: current ? `${phaseText}：${current}` : baseTitle,
      hasUnsynced: false,
      isError: false,
      unsyncedCount: 0,
      pendingCount,
    };
  }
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
