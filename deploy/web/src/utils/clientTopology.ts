import type { ClientInfo, ClientMcpTopology } from "../types.ts";

export function isHubTopologyEffective(
  topology: ClientMcpTopology,
  syncMode: string,
): boolean {
  return topology === "hub" && (syncMode === "auto" || syncMode === "stdio");
}

export function formatClientSyncBadge(
  c: Pick<
    ClientInfo,
    "sync_status" | "matched_count" | "total_vaults" | "hub_configured" | "memory_configured"
  >,
): string {
  const memSuffix = c.memory_configured ? " + 记忆" : "";
  if (c.hub_configured) {
    return (
      (c.sync_status === "synced"
        ? `统一入口 · ${c.total_vaults} 库`
        : "统一入口 · 待更新") + memSuffix
    );
  }
  return (
    (c.sync_status === "synced"
      ? `已连接 ${c.matched_count}/${c.total_vaults}`
      : `待更新 ${c.matched_count}/${c.total_vaults}`) + memSuffix
  );
}

export function summarizePreviewDiff(diff: {
  willAdd: string[];
  willKeep: string[];
  willRemove: string[];
}): { hasChanges: boolean; addCount: number; keepCount: number; removeCount: number } {
  const addCount = diff.willAdd.length;
  const keepCount = diff.willKeep.length;
  const removeCount = diff.willRemove.length;
  return {
    hasChanges: addCount > 0 || removeCount > 0,
    addCount,
    keepCount,
    removeCount,
  };
}
