import type {
  DingTalkConnectedVault,
  DingTalkConnectPayload,
  DingTalkGroupItem,
  DingTalkPrivacyMode,
  DingTalkPrivacyPayload,
  DingTalkPrivacyResponse,
  DingTalkStatusResponse,
  DingTalkTab,
  LlmEgressPolicy,
} from "../types.ts";

export const DINGTALK_MODAL_TABS: readonly { id: DingTalkTab; label: string }[] = [
  { id: "account", label: "账号连接" },
  { id: "wiki", label: "同步知识库" },
  { id: "minutes", label: "AI 听记" },
  { id: "chat", label: "群聊" },
];

export const DINGTALK_PRIVACY_LABEL =
  "私有库限制：默认关闭，不限制云端模型与远端共享；开启后仅本机访问、仅本地模型并启用凭据脱敏";

export const DINGTALK_MINUTES_RETENTION_NOTE =
  "滚动回溯天数仅控制增量拉取窗口，不会删除已归档的历史会议纪要；仅拉取文本产物，不下载音视频原文件，摘要图片不会离线保存。";

export const DINGTALK_CHAT_LOOKBACK_PRESETS = [7, 30, 90] as const;

export const DINGTALK_PRIVACY_MODES: readonly {
  id: DingTalkPrivacyMode;
  shortLabel: string;
  label: string;
}[] = [
  { id: "off", shortLabel: "OFF", label: "关闭限制" },
  { id: "only_local", shortLabel: "仅本地", label: "仅本地模型" },
  { id: "forbid", shortLabel: "禁止模型", label: "禁止模型读取" },
];

export interface DingTalkStatusBadge {
  key: string;
  label: string;
  tone: "amber" | "rose" | "cyan" | "slate";
}

export function isDingTalkSourceType(sourceType?: string): boolean {
  return (
    sourceType === "dingtalk_wiki" ||
    sourceType === "dingtalk_minutes" ||
    sourceType === "dingtalk_chat"
  );
}

export function getDingTalkBadgeLabel(sourceType?: string): string {
  switch (sourceType) {
    case "dingtalk_wiki":
      return "钉钉知识库";
    case "dingtalk_minutes":
      return "钉钉听记";
    case "dingtalk_chat":
      return "钉钉群聊";
    default:
      return "钉钉";
  }
}

export function getDingTalkSyncLabel(
  sourceType?: string,
  sensitive?: boolean,
  llmEgress?: string,
): string {
  const mode = resolvePrivacyMode(sensitive, llmEgress);
  const restricted = mode !== "off";
  switch (sourceType) {
    case "dingtalk_wiki":
      return restricted ? "钉钉知识库 · 敏感只读" : "钉钉知识库 · 只读同步";
    case "dingtalk_minutes":
      return restricted ? "钉钉 AI 听记 · 敏感只读" : "钉钉 AI 听记 · 只读同步";
    case "dingtalk_chat":
      return restricted ? "钉钉群聊 · 敏感只读" : "钉钉群聊 · 只读同步";
    default:
      return restricted ? "钉钉 · 敏感只读" : "钉钉 · 只读同步";
  }
}

export function getDingTalkTabForSourceType(sourceType?: string): DingTalkTab {
  switch (sourceType) {
    case "dingtalk_wiki":
      return "wiki";
    case "dingtalk_minutes":
      return "minutes";
    case "dingtalk_chat":
      return "chat";
    default:
      return "account";
  }
}

export function resolvePrivacyMode(
  sensitive?: boolean,
  llmEgress?: string,
): DingTalkPrivacyMode {
  if (llmEgress === "forbid") return "forbid";
  if (sensitive || llmEgress === "only_local") return "only_local";
  return "off";
}

export function getPrivacyBadgeMeta(
  sensitive?: boolean,
  llmEgress?: string,
): { mode: DingTalkPrivacyMode; shortLabel: string; label: string } {
  const mode = resolvePrivacyMode(sensitive, llmEgress);
  const match = DINGTALK_PRIVACY_MODES.find((item) => item.id === mode) || DINGTALK_PRIVACY_MODES[0];
  return { mode: match.id, shortLabel: match.shortLabel, label: match.label };
}

export function buildPrivacyPayload(
  vaultId: string,
  mode: DingTalkPrivacyMode,
): DingTalkPrivacyPayload {
  if (mode === "forbid") {
    return { vault_id: vaultId, sensitive: true, llm_egress: "forbid" };
  }
  if (mode === "only_local") {
    return { vault_id: vaultId, sensitive: true, llm_egress: "only_local" };
  }
  return { vault_id: vaultId, sensitive: false, llm_egress: "" };
}

export function buildConnectPrivacyFields(
  enabled: boolean,
  forbidLlm: boolean,
): { sensitive: boolean; llm_egress: LlmEgressPolicy } {
  if (!enabled) {
    return { sensitive: false, llm_egress: "" };
  }
  return {
    sensitive: true,
    llm_egress: forbidLlm ? "forbid" : "only_local",
  };
}

export function buildMinutesConnectPayload(opts: {
  scope: "mine" | "shared" | "all";
  days: number;
  tagId: string;
  name?: string;
  privacyEnabled?: boolean;
  forbidLlm?: boolean;
  syncNow?: boolean;
}): DingTalkConnectPayload {
  const days = Math.max(1, Number(opts.days) || 30);
  const tagId = opts.tagId.trim();
  const targetId = `${opts.scope}:${tagId || `days-${days}`}`;
  const name = opts.name?.trim() || `钉钉听记（近${days}天）`;
  const privacy = buildConnectPrivacyFields(
    Boolean(opts.privacyEnabled),
    Boolean(opts.forbidLlm),
  );
  return {
    source_type: "dingtalk_minutes",
    target_id: targetId,
    name,
    filter: {
      scope: opts.scope,
      days,
      tag_id: tagId,
    },
    sync_now: opts.syncNow ?? true,
    async: true,
    ...privacy,
  };
}

export function buildChatConnectPayload(opts: {
  chatScopeMode: "allowlist" | "all_groups";
  conversationIds: readonly string[];
  name?: string;
  days?: number;
  privacyEnabled?: boolean;
  forbidLlm?: boolean;
  syncNow?: boolean;
}): DingTalkConnectPayload {
  const privacy = buildConnectPrivacyFields(
    Boolean(opts.privacyEnabled),
    Boolean(opts.forbidLlm),
  );
  const clampedDays =
    opts.days !== undefined
      ? Math.max(1, Math.min(365, Math.round(Number(opts.days) || 1)))
      : undefined;
  if (opts.chatScopeMode === "all_groups") {
    return {
      source_type: "dingtalk_chat",
      target_id: "all_groups",
      name: opts.name?.trim() || "钉钉全部群聊",
      filter: {
        chat_scope_mode: "all_groups",
        ...(clampedDays !== undefined ? { days: clampedDays } : {}),
      },
      sync_now: opts.syncNow ?? true,
      async: true,
      ...privacy,
    };
  }
  const uniqueIds: string[] = [];
  const seen = new Set<string>();
  for (const raw of opts.conversationIds) {
    const id = raw.trim();
    if (id && !seen.has(id)) {
      seen.add(id);
      uniqueIds.push(id);
    }
  }
  if (uniqueIds.length === 0) {
    throw new Error("请至少勾选一个群聊");
  }
  return {
    source_type: "dingtalk_chat",
    name: opts.name?.trim() || `钉钉群聊（${uniqueIds.length}个群）`,
    filter: {
      chat_scope_mode: "allowlist",
      conversation_ids: uniqueIds,
      ...(clampedDays !== undefined ? { days: clampedDays } : {}),
    },
    sync_now: opts.syncNow ?? true,
    async: true,
    ...privacy,
  };
}

export function filterDingTalkGroups(
  groups: readonly DingTalkGroupItem[],
  query: string,
): DingTalkGroupItem[] {
  const needle = query.trim().toLowerCase();
  if (!needle) return [...groups];
  return groups.filter(
    (g) =>
      g.name.toLowerCase().includes(needle) ||
      g.conversation_id.toLowerCase().includes(needle),
  );
}

export function getDingTalkVaultStatusBadges(
  vault?: Partial<DingTalkConnectedVault> | null,
): DingTalkStatusBadge[] {
  if (!vault) return [];
  const badges: DingTalkStatusBadge[] = [];
  const rawStatus = `${vault.last_status || vault.sync_status || ""}`.trim().toLowerCase();
  if (vault.last_partial_at || rawStatus === "partial" || rawStatus === "partial_stale") {
    badges.push({ key: "partial", label: "部分成功", tone: "amber" });
  }
  if (rawStatus === "failed" || rawStatus === "error") {
    badges.push({ key: "failed", label: "同步失败", tone: "rose" });
  }
  if (vault.redaction_state === "pending_cleanup") {
    badges.push({ key: "pending_cleanup", label: "待清理脱敏", tone: "rose" });
  } else if (vault.redaction_state === "failed") {
    badges.push({ key: "redaction_failed", label: "脱敏失败", tone: "rose" });
  } else if (
    vault.redaction_state === "redacting" ||
    vault.redaction_state === "in_progress"
  ) {
    badges.push({ key: "redacting", label: "脱敏中", tone: "cyan" });
  }
  if (vault.fetch_mode === "per_group_fallback") {
    badges.push({ key: "per_group_fallback", label: "逐群回退拉取", tone: "amber" });
  }
  const skipped = vault.dm_skipped_count ?? 0;
  if (skipped > 0) {
    badges.push({
      key: "dm_skipped",
      label: `已跳过私聊 ${skipped}`,
      tone: "slate",
    });
  }
  return badges;
}

export function applyVaultPrivacyUpdate(
  current: DingTalkStatusResponse | null,
  vaultId: string,
  payload: DingTalkPrivacyPayload,
  res: DingTalkPrivacyResponse,
): DingTalkStatusResponse | null {
  if (res.status) {
    return res.status;
  }
  if (!current) return null;
  const nextSensitive = res.sensitive ?? payload.sensitive;
  const nextEgress = res.llm_egress ?? payload.llm_egress;
  return {
    ...current,
    connected_vaults: (current.connected_vaults || []).map((v) =>
      v.vault_id === vaultId
        ? {
            ...v,
            sensitive: nextSensitive,
            llm_egress: nextEgress,
            ...(res.redaction_state !== undefined
              ? { redaction_state: res.redaction_state }
              : {}),
          }
        : v,
    ),
  };
}
