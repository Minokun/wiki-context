import type { AsyncJobRecord, VaultInfo } from "../types";
import { parseTimestamp } from "./time.ts";

export interface VaultTimestamps {
  createdAt: string;
  updatedAt: string;
}

/**
 * Resolve normalized creation and latest-update timestamps for a vault card.
 */
export function resolveVaultTimestamps(
  v: Pick<
    VaultInfo,
    | "created_at"
    | "added_at"
    | "updated_at"
    | "generated_at"
    | "ima_last_synced_at"
    | "nas_last_synced_at"
    | "svn_last_synced_at"
    | "feishu_last_synced_at"
    | "dingtalk_last_synced_at"
  >,
): VaultTimestamps {
  const createdAt = (v.created_at || v.added_at || "").trim();
  const candidates = [
    v.updated_at,
    v.generated_at,
    v.ima_last_synced_at,
    v.nas_last_synced_at,
    v.svn_last_synced_at,
    v.feishu_last_synced_at,
    v.dingtalk_last_synced_at,
  ]
    .map((s) => (s || "").trim())
    .filter(Boolean);

  let best = "";
  let bestMs = -Infinity;
  for (const cand of candidates) {
    const parsed = parseTimestamp(cand);
    const ms = parsed ? parsed.getTime() : NaN;
    if (Number.isFinite(ms) && ms > bestMs) {
      bestMs = ms;
      best = cand;
    }
  }
  const updatedAt = best || candidates[0] || "";
  return { createdAt, updatedAt };
}

export type VaultSidebarInput = Pick<
  VaultInfo,
  | "id"
  | "kind"
  | "ready"
  | "disconnected"
  | "access_revoked"
  | "access_revoked_reason"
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
    case "scanning":
      return "正在扫描文件";
    case "checking":
      return "正在校验变更";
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
    case "scanning":
      return done > 0 ? `扫描中 (${done})` : "扫描文件中";
    case "checking":
      return total > 0 ? `校验 ${done}/${total}` : "校验中";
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
      return total > 0 && done > 0 && done < total
        ? `建索引 ${done}/${total}`
        : "建索引中";
    default:
      return "正在同步";
  }
}

export function formatElapsedDuration(
  startedAt?: string | null,
  nowMs: number = Date.now(),
): string {
  if (!startedAt) return "";
  const startMs = Date.parse(startedAt);
  if (Number.isNaN(startMs)) return "";
  const sec = Math.max(0, Math.floor((nowMs - startMs) / 1000));
  if (sec < 60) return `${sec}秒`;
  if (sec < 3600) {
    const mins = Math.floor(sec / 60);
    const remSec = String(sec % 60).padStart(2, "0");
    return `${mins}分${remSec}秒`;
  }
  const hours = Math.floor(sec / 3600);
  const remMins = String(Math.floor((sec % 3600) / 60)).padStart(2, "0");
  return `${hours}小时${remMins}分`;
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
    if (v.disconnected) {
      return {
        subtitle: "共享 · 已断开",
        title: "已手动断开，可随时一键重连",
        hasUnsynced: false,
        isError: false,
        unsyncedCount: 0,
        pendingCount: 0,
      };
    }
    if (v.access_revoked) {
      return {
        subtitle: "共享 · 权限已收回",
        title: v.access_revoked_reason || v.online_error || "服务端已收回该知识库访问权限",
        hasUnsynced: false,
        isError: false,
        unsyncedCount: 0,
        pendingCount: 0,
      };
    }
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

export interface GlobalVaultTotals {
  vaultCount: number;
  localCount: number;
  remoteCount: number;
  docs: number;
  wikiDocs: number;
  activeMemoryNotes: number;
  sections: number;
  sourceBytes: number;
  workspaceBytes: number;
  unsyncedCount: number;
  pendingCompileCount: number;
  syncingCount: number;
  compilingCount: number;
}

/** Aggregate document, summary, memory, index, byte, and active job counts across all vaults. */
export function computeGlobalVaultTotals(
  vaults: Pick<
    VaultInfo,
    | "id"
    | "kind"
    | "docs"
    | "wiki_docs"
    | "active_memory_notes"
    | "sections"
    | "source_bytes"
    | "workspace_bytes"
    | "unsynced_count"
    | "uncompiled_count"
    | "stale_count"
    | "sync_job"
    | "compile_job"
  >[],
  syncJobs?: Record<string, Pick<AsyncJobRecord, "status">>,
  compileJobs?: Record<string, Pick<AsyncJobRecord, "status">>,
): GlobalVaultTotals {
  let localCount = 0;
  let remoteCount = 0;
  let docs = 0;
  let wikiDocs = 0;
  let activeMemoryNotes = 0;
  let sections = 0;
  let sourceBytes = 0;
  let workspaceBytes = 0;
  let unsyncedCount = 0;
  let pendingCompileCount = 0;
  let syncingCount = 0;
  let compilingCount = 0;

  for (const v of vaults) {
    const isLocal = v.kind !== "remote";
    if (isLocal) localCount += 1;
    else remoteCount += 1;

    docs += Math.max(0, v.docs || 0);
    wikiDocs += Math.max(0, v.wiki_docs || 0);
    activeMemoryNotes += Math.max(0, v.active_memory_notes || 0);
    sections += Math.max(0, v.sections || 0);
    sourceBytes += Math.max(0, v.source_bytes || 0);
    workspaceBytes += Math.max(0, v.workspace_bytes || 0);

    if (isLocal) {
      unsyncedCount += Math.max(0, v.unsynced_count || 0);
      pendingCompileCount += Math.max(0, (v.uncompiled_count || 0) + (v.stale_count || 0));
    }

    const syncRunning = (syncJobs?.[v.id]?.status || v.sync_job?.status) === "running";
    if (syncRunning) syncingCount += 1;

    const compileRunning = (compileJobs?.[v.id]?.status || v.compile_job?.status) === "running";
    if (compileRunning) compilingCount += 1;
  }

  return {
    vaultCount: vaults.length,
    localCount,
    remoteCount,
    docs,
    wikiDocs,
    activeMemoryNotes,
    sections,
    sourceBytes,
    workspaceBytes,
    unsyncedCount,
    pendingCompileCount,
    syncingCount,
    compilingCount,
  };
}

export interface VaultCallShareItem {
  id: string;
  name: string;
  count: number;
  pct: number;
  isOther: boolean;
}

export interface VaultCallDistribution {
  total: number;
  matchedCalls: number;
  otherCalls: number;
  zeroCount: number;
  activeItems: VaultCallShareItem[];
}

/** Build sorted 24h query distribution hiding zero-query vaults and accounting for unmatched calls. */
export function buildVaultCallDistribution(
  vaults: Pick<VaultInfo, "id" | "name">[],
  byVault: { vault_id: string; count: number }[] | undefined,
  totalCalls: number,
): VaultCallDistribution {
  const countMap: Record<string, number> = {};
  for (const row of byVault || []) {
    if (!row?.vault_id) continue;
    countMap[row.vault_id] = (countMap[row.vault_id] || 0) + Math.max(0, row.count || 0);
  }

  const activeRows: { id: string; name: string; count: number; order: number }[] = [];
  let zeroCount = 0;
  let matchedCalls = 0;

  vaults.forEach((v, idx) => {
    const cnt = countMap[v.id] || 0;
    if (cnt > 0) {
      matchedCalls += cnt;
      activeRows.push({ id: v.id, name: v.name || v.id, count: cnt, order: idx });
    } else {
      zeroCount += 1;
    }
  });

  activeRows.sort((a, b) => b.count - a.count || a.order - b.order);

  const total = Math.max(0, totalCalls || 0);
  const otherCalls = Math.max(0, total - matchedCalls);
  const denominator = Math.max(1, total, matchedCalls);

  const activeItems: VaultCallShareItem[] = activeRows.map((r) => ({
    id: r.id,
    name: r.name,
    count: r.count,
    pct: (r.count / denominator) * 100,
    isOther: false,
  }));

  if (otherCalls > 0) {
    activeItems.push({
      id: "__other__",
      name: "其他 / 跨库",
      count: otherCalls,
      pct: (otherCalls / denominator) * 100,
      isOther: true,
    });
  }

  return {
    total,
    matchedCalls,
    otherCalls,
    zeroCount,
    activeItems,
  };
}

/** Resolve primary card danger action: connected remote vaults soft-disconnect instead of hard-remove. */
export function getVaultCardRemoteAction(
  v: Pick<VaultInfo, "kind" | "disconnected" | "access_revoked">,
): "disconnect" | "remove" {
  if (v.kind === "remote" && !v.disconnected && !v.access_revoked) {
    return "disconnect";
  }
  return "remove";
}

function stripGatewayUrl(raw?: string): string {
  return (raw || "")
    .trim()
    .replace(/^https?:\/\//i, "")
    .replace(/\/+$/, "");
}

export function formatRemoteHostBadge(
  v: Pick<VaultInfo, "remote_host" | "gateway_url">,
): string {
  const host = (v.remote_host || "").trim();
  if (host) return host;
  return stripGatewayUrl(v.gateway_url) || "远程主机";
}

export type RemoteHostVaultInput = Pick<
  VaultInfo,
  | "id"
  | "kind"
  | "gateway_url"
  | "mcp_url"
  | "instance_id"
  | "remote_host"
  | "disconnected"
  | "access_revoked"
  | "ready"
>;

export interface RemoteHostGroup<T extends RemoteHostVaultInput = RemoteHostVaultInput> {
  key: string;
  hostLabel: string;
  gatewayAddress: string;
  vaults: T[];
  connectedIds: string[];
  disconnectedIds: string[];
  revokedIds: string[];
  connectedCount: number;
  disconnectedCount: number;
  revokedCount: number;
  errorCount: number;
}

/** Group remote vaults by host instance_id (or gateway address fallback) with per-host status counts. */
export function groupRemoteVaultsByHost<T extends RemoteHostVaultInput>(
  vaults: readonly T[],
): RemoteHostGroup<T>[] {
  const map = new Map<string, RemoteHostGroup<T>>();
  for (const v of vaults) {
    if (v.kind !== "remote") continue;
    const gwAddr = stripGatewayUrl(v.gateway_url || v.mcp_url?.replace(/\/mcp\/[^/]+$/, ""));
    const inst = (v.instance_id || "").trim();
    const key = inst || gwAddr || v.id;
    let group = map.get(key);
    if (!group) {
      group = {
        key,
        hostLabel: (v.remote_host || "").trim() || gwAddr || "未知远程主机",
        gatewayAddress: gwAddr,
        vaults: [],
        connectedIds: [],
        disconnectedIds: [],
        revokedIds: [],
        connectedCount: 0,
        disconnectedCount: 0,
        revokedCount: 0,
        errorCount: 0,
      };
      map.set(key, group);
    } else if (group.hostLabel === group.gatewayAddress && (v.remote_host || "").trim()) {
      group.hostLabel = (v.remote_host || "").trim();
    } else if (!group.gatewayAddress && gwAddr) {
      group.gatewayAddress = gwAddr;
    }

    group.vaults.push(v);
    if (v.disconnected) {
      group.disconnectedIds.push(v.id);
      group.disconnectedCount += 1;
    } else if (v.access_revoked) {
      group.revokedIds.push(v.id);
      group.revokedCount += 1;
    } else {
      group.connectedIds.push(v.id);
      group.connectedCount += 1;
      if (!v.ready) group.errorCount += 1;
    }
  }
  return Array.from(map.values());
}
