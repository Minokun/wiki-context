import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  Archive,
  BookOpen,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  CloudDownload,
  Copy,
  Edit3,
  ExternalLink,
  Eye,
  EyeOff,
  FileText,
  FolderInput,
  FolderTree,
  GitBranch,
  Globe,
  HardDrive,
  KeyRound,
  Layers,
  Link2,
  Loader2,
  Lock,
  MessagesSquare,
  Plus,
  RefreshCw,
  Server,
  Settings2,
  ShieldAlert,
  Sparkles,
  Square,
  Trash2,
  Unlink,
  X,
} from "lucide-react";
import { api } from "../api/client";
import { formatShanghaiDateTime } from "../utils/time";
import {
  buildVaultCallDistribution,
  computeGlobalVaultTotals,
  formatElapsedDuration,
  formatRemoteHostBadge,
  formatSyncPhase,
  formatSyncProgressLabel,
  formatUnsyncedTooltip,
  getVaultCardRemoteAction,
  getVaultSummaryStatusText,
  groupRemoteVaultsByHost,
  resolveVaultTimestamps,
  type RemoteHostGroup,
} from "../utils/vaultStatus";
import { AddVaultSourceModal } from "../components/AddVaultSourceModal";
import { BrandGlyph } from "../components/BrandIcons";
import { FolderPickerModal } from "../components/FolderPickerModal";
import { DingTalkConnectModal } from "../components/DingTalkConnectModal";
import { ImaConnectModal } from "../components/ImaConnectModal";
import { NasConnectModal } from "../components/NasConnectModal";
import { SvnConnectModal } from "../components/SvnConnectModal";
import { FeishuConnectModal } from "../components/FeishuConnectModal";
import {
  buildConfiguredSourceChips,
  buildVaultSourceOptions,
  hasSourceAttention,
  type ConfiguredSourceChip,
  type VaultSourceId,
} from "../utils/vaultSources";
import {
  DINGTALK_PRIVACY_MODES,
  applyVaultPrivacyUpdate,
  buildPrivacyPayload,
  getDingTalkBadgeLabel,
  getDingTalkSyncLabel,
  getDingTalkTabForSourceType,
  getDingTalkVaultStatusBadges,
  getPrivacyBadgeMeta,
  isDingTalkSourceType,
  resolvePrivacyMode,
} from "../utils/dingtalk";
import {
  copyToClipboard,
  isTauriRuntime,
  openNativeDirectory,
  pickNativeDirectory,
  subscribeNativeFileDrop,
} from "../platform/adapter";
import type {
  AsyncJobRecord,
  DingTalkConnectedVault,
  DingTalkPrivacyMode,
  DingTalkStatusResponse,
  DingTalkTab,
  ImaStatusResponse,
  ImportContentResponse,
  LlmCompilerStatus,
  LogStatsResponse,
  MemoryDreamReport,
  MemoryItem,
  MemoryLintReport,
  NasStatusResponse,
  SvnStatusResponse,
  FeishuStatusResponse,
  VaultInfo,
} from "../types";

interface VaultsPageProps {
  vaults: VaultInfo[];
  vaultsDir?: string;
  activeVaultId: string;
  onSelectVault: (vaultId: string) => void;
  llmCompiler: LlmCompilerStatus | null;
  stats: LogStatsResponse | null;
  compileJobs: Record<string, AsyncJobRecord>;
  onTrackCompileJob: (vaultId: string, job: AsyncJobRecord) => void;
  syncJobs: Record<string, AsyncJobRecord>;
  onTrackSyncJob: (vaultId: string, job: AsyncJobRecord) => void;
  openOnboardSignal?: number;
  onOpenAgentConfig: () => void;
  onRefresh: () => void | Promise<void>;
  onToast: (kind: "success" | "error" | "info", msg: string) => void;
  onOpenPlayground: (vaultId: string, query?: string) => void;
  onOpenMemoryPage?: () => void;
}

type VaultSubTab = "structure" | "memory" | "synonyms";

function formatCompilePhase(phase?: string): string {
  switch (phase) {
    case "planning":
      return "正在扫描新增文档";
    case "compiling_new":
      return "AI 正在整理新文档";
    case "refreshing_stale":
      return "正在更新变更内容";
    case "consolidating_notes":
      return "正在合并补充说明";
    case "cancelling":
      return "正在安全停止并保存已完成内容";
    case "rebuilding_index":
      return "正在更新搜索索引";
    default:
      return "正在自动整理";
  }
}

const MEMORY_KIND_LABELS: Record<string, string> = {
  errata: "纠错",
  decision: "决策",
  insight: "经验",
  glossary: "术语",
  profile: "个人画像",
  preference: "偏好习惯",
  rule: "硬性规则",
  reference: "参考入口",
  fact: "项目事实",
  procedure: "实操流程",
  episode: "阶段记录",
};

const MEMORY_STATUS_LABELS: Record<string, string> = {
  active: "生效中",
  superseded: "已被替代",
  consolidated: "已沉淀",
  archived: "已归档",
};

function formatRemoteEgressBadge(egress?: VaultInfo["llm_egress"]): {
  label: string;
  cls: string;
} {
  switch (egress) {
    case "allow":
      return {
        label: "允许远端与云端大模型",
        cls: "bg-emerald-100 text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300",
      };
    case "only_local":
      return {
        label: "仅限本地大模型",
        cls: "bg-amber-100 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300",
      };
    case "forbid":
      return {
        label: "禁止大模型读取",
        cls: "bg-rose-100 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300",
      };
    default:
      return {
        label: "未声明",
        cls: "bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300",
      };
  }
}

function formatBytes(bytes?: number): string {
  if (!bytes || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let val = bytes;
  let idx = 0;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  const fixed = idx === 0 ? 0 : idx <= 2 ? 1 : 2;
  return `${val.toFixed(fixed)} ${units[idx]}`;
}

export const VaultsPage: React.FC<VaultsPageProps> = ({
  vaults,
  vaultsDir,
  activeVaultId,
  onSelectVault,
  llmCompiler,
  stats,
  compileJobs,
  onTrackCompileJob,
  syncJobs,
  onTrackSyncJob,
  openOnboardSignal = 0,
  onOpenAgentConfig,
  onRefresh,
  onToast,
  onOpenPlayground,
  onOpenMemoryPage,
}) => {
  const activeVault = vaults.find((v) => v.id === activeVaultId) || vaults[0] || null;
  const [subTab, setSubTab] = useState<VaultSubTab>("structure");

  // Picker mode: "onboard" (new vault) vs "mount" (zero-copy extra mount) vs "relink" (update moved source dir)
  const [pickerMode, setPickerMode] = useState<"onboard" | "mount" | "relink">("onboard");
  const [relinkMountName, setRelinkMountName] = useState("");
  const [pickerOpen, setPickerOpen] = useState(false);
  const [importUrlOpen, setImportUrlOpen] = useState(false);
  const [importUrlRaw, setImportUrlRaw] = useState("");
  const [importUrlFolder, setImportUrlFolder] = useState("");
  const [importUrlOverwrite, setImportUrlOverwrite] = useState(false);
  const [importUrlSubmitting, setImportUrlSubmitting] = useState(false);
  const [importUrlResult, setImportUrlResult] = useState<Awaited<ReturnType<typeof api.importVaultUrls>> | null>(null);
  const [importContentOpen, setImportContentOpen] = useState(false);
  const [importContentRaw, setImportContentRaw] = useState("");
  const [importContentTitle, setImportContentTitle] = useState("");
  const [importContentUrl, setImportContentUrl] = useState("");
  const [importContentFormat, setImportContentFormat] = useState<"auto" | "html" | "markdown">("auto");
  const [importContentFolder, setImportContentFolder] = useState("");
  const [importContentOverwrite, setImportContentOverwrite] = useState(false);
  const [importContentSubmitting, setImportContentSubmitting] = useState(false);
  const [importContentResult, setImportContentResult] = useState<ImportContentResponse | null>(null);
  const [imaStubsExpanded, setImaStubsExpanded] = useState(false);
  const [addSourceModalOpen, setAddSourceModalOpen] = useState(false);
  const [imaModalOpen, setImaModalOpen] = useState(false);
  const [nasModalOpen, setNasModalOpen] = useState(false);
  const [nasInitialConnId, setNasInitialConnId] = useState("");
  const [svnModalOpen, setSvnModalOpen] = useState(false);
  const [svnInitialConnId, setSvnInitialConnId] = useState("");
  const [feishuModalOpen, setFeishuModalOpen] = useState(false);
  const [feishuInitialConnId, setFeishuInitialConnId] = useState("");
  const [dingtalkModalOpen, setDingtalkModalOpen] = useState(false);
  const [dingtalkInitialTab, setDingtalkInitialTab] = useState<DingTalkTab>("account");
  const [savingPrivacyVaultId, setSavingPrivacyVaultId] = useState("");
  const [hostBatchBusy, setHostBatchBusy] = useState<
    Record<string, "disconnect" | "reconnect" | "">
  >({});
  const [collapsedRemoteHosts, setCollapsedRemoteHosts] = useState<Record<string, boolean>>({});
  const localVaults = useMemo(() => vaults.filter((v) => v.kind !== "remote"), [vaults]);
  const remoteHostGroups = useMemo(() => groupRemoteVaultsByHost(vaults), [vaults]);
  const [imaStatus, setImaStatus] = useState<ImaStatusResponse | null>(null);
  const [dingtalkStatus, setDingtalkStatus] = useState<DingTalkStatusResponse | null>(null);
  const [nasStatus, setNasStatus] = useState<NasStatusResponse | null>(null);
  const [svnStatus, setSvnStatus] = useState<SvnStatusResponse | null>(null);
  const [feishuStatus, setFeishuStatus] = useState<FeishuStatusResponse | null>(null);
  const sourceOptions = useMemo(
    () => buildVaultSourceOptions({ imaStatus, dingtalkStatus, nasStatus, svnStatus, feishuStatus }),
    [imaStatus, dingtalkStatus, nasStatus, svnStatus, feishuStatus],
  );
  const configuredSources = useMemo(
    () => buildConfiguredSourceChips({ imaStatus, dingtalkStatus, nasStatus, svnStatus, feishuStatus }),
    [imaStatus, dingtalkStatus, nasStatus, svnStatus, feishuStatus],
  );
  const sourceNeedsAttention = hasSourceAttention(sourceOptions);

  const openConfiguredSourceModal = (chipId: ConfiguredSourceChip["id"]) => {
    refreshIntegrationsStatus();
    if (chipId === "dingtalk") {
      setDingtalkInitialTab("account");
      setDingtalkModalOpen(true);
    } else if (chipId === "nas") {
      setNasInitialConnId("");
      setNasModalOpen(true);
    } else if (chipId === "svn") {
      setSvnInitialConnId("");
      setSvnModalOpen(true);
    } else if (chipId === "feishu") {
      setFeishuInitialConnId("");
      setFeishuModalOpen(true);
    } else if (chipId === "ima") {
      setImaModalOpen(true);
    }
  };
  const [syncNowMs, setSyncNowMs] = useState(() => Date.now());
  const hasAnyRunningSync = useMemo(
    () =>
      Object.values(syncJobs).some((j) => j?.status === "running") ||
      vaults.some((v) => v.sync_job?.status === "running"),
    [syncJobs, vaults],
  );
  useEffect(() => {
    if (!hasAnyRunningSync) return;
    setSyncNowMs(Date.now());
    const iv = window.setInterval(() => setSyncNowMs(Date.now()), 1000);
    return () => window.clearInterval(iv);
  }, [hasAnyRunningSync]);

  const dingtalkConnectedMap = useMemo(() => {
    const map = new Map<string, DingTalkConnectedVault>();
    for (const item of dingtalkStatus?.connected_vaults || []) {
      if (item.vault_id) map.set(item.vault_id, item);
    }
    return map;
  }, [dingtalkStatus]);

  const handleSetDingTalkPrivacy = async (vaultId: string, mode: DingTalkPrivacyMode) => {
    if (savingPrivacyVaultId === vaultId) return;
    setSavingPrivacyVaultId(vaultId);
    try {
      const payload = buildPrivacyPayload(vaultId, mode);
      const res = await api.setDingTalkVaultPrivacy(payload);
      setDingtalkStatus((prev) => applyVaultPrivacyUpdate(prev, vaultId, payload, res));
      onToast(
        "success",
        mode === "forbid"
          ? "已设为禁止所有模型读取（含本地模型）并启用凭据脱敏"
          : mode === "only_local"
            ? "已开启私有库限制：仅本机访问、仅本地模型并启用凭据脱敏"
            : "已关闭私有库限制（不限制云端模型与远端共享）",
      );
      await onRefresh();
    } catch (e) {
      onToast("error", `更新隐私限制失败：${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setSavingPrivacyVaultId((cur) => (cur === vaultId ? "" : cur));
    }
  };

  const refreshIntegrationsStatus = () => {
    void Promise.all([
      api.getImaStatus().then((st) => setImaStatus(st)).catch(() => setImaStatus(null)),
      api.getDingTalkStatus().then((st) => setDingtalkStatus(st)).catch(() => setDingtalkStatus(null)),
      api.getNasStatus().then((st) => setNasStatus(st)).catch(() => setNasStatus(null)),
      api.getSvnStatus().then((st) => setSvnStatus(st)).catch(() => setSvnStatus(null)),
      api.getFeishuStatus().then((st) => setFeishuStatus(st)).catch(() => setFeishuStatus(null)),
    ]);
  };

  const integrationVaultSig = useMemo(
    () =>
      vaults
        .filter(
          (v) =>
            v.source_type === "ima" ||
            v.source_type === "nas" ||
            v.source_type === "svn" ||
            v.source_type === "feishu" ||
            isDingTalkSourceType(v.source_type),
        )
        .map((v) => v.id)
        .sort()
        .join(","),
    [vaults],
  );

  useEffect(() => {
    refreshIntegrationsStatus();
  }, [integrationVaultSig]);

  // Onboarding state
  const [selectedPath, setSelectedPath] = useState("");
  const [inspected, setInspected] = useState<{
    kind: string;
    suggested_name: string;
    suggested_id: string;
    detected_layout: string;
    recommended_storage_mode?: "managed" | "in_place";
    file_count: number;
    loose_total?: number;
    warnings?: string[];
  } | null>(null);
  const [vaultIdInput, setVaultIdInput] = useState("");
  const [vaultNameInput, setVaultNameInput] = useState("");
  const [layoutInput, setLayoutInput] = useState("zh");
  const [storageModeInput, setStorageModeInput] = useState<"managed" | "in_place">("managed");
  const [onboardAutoCompile, setOnboardAutoCompile] = useState(false);
  const [onboarding, setOnboarding] = useState(false);

  // Safe removal confirmation <dialog> state
  const [removeTarget, setRemoveTarget] = useState<VaultInfo | null>(null);
  const [removeCleanupWs, setRemoveCleanupWs] = useState(true);
  const removeDialogRef = useRef<HTMLDialogElement | null>(null);

  useEffect(() => {
    const dlg = removeDialogRef.current;
    if (!dlg) return;
    if (removeTarget) {
      setRemoveCleanupWs(removeTarget.storage_mode === "managed");
      if (!dlg.open) {
        dlg.showModal();
      }
    } else if (dlg.open) {
      dlg.close();
    }
  }, [removeTarget]);

  // Plan Preview, Lint & Rename state
  const [compilePlan, setCompilePlan] = useState<{
    vaultId: string;
    uncompiled_sources: string[];
    stale_pages: string[];
    cluster_count?: number;
  } | null>(null);
  const [queueOpen, setQueueOpen] = useState(false);
  const [lintReport, setLintReport] = useState<{
    vaultId: string;
    ok: boolean;
    error_count: number;
    warning_count: number;
    errors: { code: string; file: string; detail: string }[];
  } | null>(null);
  const [renameTarget, setRenameTarget] = useState<{ oldId: string; newId: string } | null>(null);

  // Collapsible directory preview in VaultsPage
  const [expandedDirs, setExpandedDirs] = useState<Record<string, boolean>>({});

  // Collapsible technical metadata in right maintenance drawer
  const [showMeta, setShowMeta] = useState(false);

  // Synonyms state
  const [synGroups, setSynGroups] = useState<{ canonical: string; aliases: string }[]>([]);
  const [synLoading, setSynLoading] = useState(false);

  // Domain Profile state (AI auto-maintained or manually locked)
  const [profileDomain, setProfileDomain] = useState("");
  const [profileHints, setProfileHints] = useState("");
  const [profileTips, setProfileTips] = useState("");
  const [profileBusy, setProfileBusy] = useState<"" | "save" | "generate" | "unlock">("");

  useEffect(() => {
    const dp = activeVault?.domain_profile;
    setProfileDomain(dp?.domain || "");
    setProfileHints((dp?.entity_hints || []).join("；"));
    setProfileTips(dp?.query_tips || "");
  }, [activeVault?.id, activeVault?.domain_profile?.domain, activeVault?.domain_profile?.updated_at, activeVault?.domain_profile?.locked]);

  const handleDomainProfileAction = async (action: "save" | "generate" | "unlock") => {
    if (!activeVault || activeVault.kind !== "local" || profileBusy) return;
    setProfileBusy(action);
    try {
      const hints = profileHints
        .split(/[;；\n]+/)
        .map((s) => s.trim())
        .filter(Boolean)
        .slice(0, 6);
      const res = await api.saveDomainProfile({
        vault_id: activeVault.id,
        action,
        ...(action === "save"
          ? { domain: profileDomain.trim(), entity_hints: hints, query_tips: profileTips.trim() }
          : {}),
      });
      if (action === "generate") {
        onToast("success", `已通过 AI 生成「${activeVault.name}」的领域画像`);
      } else if (action === "unlock") {
        onToast("info", "已恢复 AI 自动维护，目录/文档增长时将自动更新");
      } else {
        onToast("success", `已保存「${activeVault.name}」的手动领域画像（已锁定）`);
      }
      if (res.domain_profile) {
        setProfileDomain(res.domain_profile.domain || "");
        setProfileHints((res.domain_profile.entity_hints || []).join(" / "));
        setProfileTips(res.domain_profile.query_tips || "");
      }
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setProfileBusy("");
    }
  };

  // Remote connection & credential management state
  const [remoteGatewayInput, setRemoteGatewayInput] = useState("");
  const [remoteTokenInput, setRemoteTokenInput] = useState("");
  const [remoteShowToken, setRemoteShowToken] = useState(false);
  const [remoteSyncClients, setRemoteSyncClients] = useState(true);
  const [remoteBusy, setRemoteBusy] = useState<"" | "test" | "update" | "disconnect" | "reconnect">("");
  const [remoteDescInput, setRemoteDescInput] = useState("");
  const [remoteDescBusy, setRemoteDescBusy] = useState(false);

  useEffect(() => {
    setRemoteGatewayInput(activeVault?.kind === "remote" ? activeVault.gateway_url || "" : "");
    setRemoteTokenInput("");
    setRemoteShowToken(false);
    setRemoteSyncClients(true);
  }, [activeVault?.id, activeVault?.kind, activeVault?.gateway_url]);

  useEffect(() => {
    setRemoteDescInput(activeVault?.kind === "remote" ? activeVault.manual_description || "" : "");
  }, [activeVault?.id, activeVault?.kind, activeVault?.manual_description]);

  const handleSaveRemoteDescription = async () => {
    if (!activeVault || activeVault.kind !== "remote" || remoteDescBusy) return;
    setRemoteDescBusy(true);
    try {
      const trimmed = remoteDescInput.trim().slice(0, 120);
      await api.saveRemoteDescription(activeVault.id, trimmed);
      setRemoteDescInput(trimmed);
      await onRefresh();
      onToast("success", trimmed ? "已保存问答路由备注" : "已清空问答路由备注");
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setRemoteDescBusy(false);
    }
  };

  const handleTestRemote = async () => {
    if (!activeVault || activeVault.kind !== "remote" || remoteBusy) return;
    setRemoteBusy("test");
    try {
      const res = await api.testRemote(activeVault.id);
      if (res.ok) {
        onToast(
          "success",
          `连接正常（${res.uid || activeVault.remote_uid || "ok"} · ${res.latency_ms}ms · ${res.docs ?? activeVault.docs} 篇文档）`,
        );
      } else {
        onToast("error", `连接异常：${res.error || "认证失败"}`);
      }
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setRemoteBusy("");
    }
  };

  const handleDisconnectRemote = async (target?: VaultInfo) => {
    const v = target ?? activeVault;
    if (!v || v.kind !== "remote" || remoteBusy) return;
    setRemoteBusy("disconnect");
    try {
      await api.disconnectRemote({ vault_id: v.id, sync_clients: true });
      onToast("info", `已断开远程共享库「${v.name}」，状态已置灰，可随时一键重连`);
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setRemoteBusy("");
    }
  };

  const handleReconnectRemote = async (target?: VaultInfo) => {
    const v = target ?? activeVault;
    if (!v || v.kind !== "remote" || remoteBusy) return;
    setRemoteBusy("reconnect");
    try {
      const res = await api.reconnectRemote({ vault_id: v.id, sync_clients: true });
      onToast(
        "success",
        `已重新连接「${v.name}」（${res.uid} · ${res.docs} 篇文档），并已同步本机 AI 工具`,
      );
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setRemoteBusy("");
    }
  };

  const handleBatchDisconnectHost = async (group: RemoteHostGroup<VaultInfo>) => {
    if (group.connectedIds.length === 0 || hostBatchBusy[group.key]) return;
    setHostBatchBusy((prev) => ({ ...prev, [group.key]: "disconnect" }));
    try {
      const res = await api.batchDisconnectRemotes({
        vault_ids: group.connectedIds,
        sync_clients: true,
      });
      onToast(
        "info",
        `已一键断开「${group.hostLabel}」的 ${res.count} 个远程库（已置灰保留，可随时一键重连）`,
      );
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setHostBatchBusy((prev) => ({ ...prev, [group.key]: "" }));
    }
  };

  const handleBatchReconnectHost = async (group: RemoteHostGroup<VaultInfo>) => {
    const targetIds = [...group.disconnectedIds, ...group.revokedIds];
    if (targetIds.length === 0 || hostBatchBusy[group.key]) return;
    setHostBatchBusy((prev) => ({ ...prev, [group.key]: "reconnect" }));
    try {
      const res = await api.batchReconnectRemotes({
        vault_ids: targetIds,
        sync_clients: true,
      });
      if (res.failed.length > 0 && res.count === 0) {
        onToast("error", `重连「${group.hostLabel}」失败：${res.failed[0].error}`);
      } else if (res.failed.length > 0) {
        onToast(
          "info",
          `已重连「${group.hostLabel}」${res.count} 个库，${res.failed.length} 个未恢复（${res.failed[0].error}）`,
        );
      } else {
        onToast(
          "success",
          `已一键重连「${group.hostLabel}」的 ${res.count} 个远程库，并已同步本机 AI 工具`,
        );
      }
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setHostBatchBusy((prev) => ({ ...prev, [group.key]: "" }));
    }
  };

  const handleUpdateRemote = async () => {
    if (!activeVault || activeVault.kind !== "remote" || remoteBusy) return;
    const nextUrl = remoteGatewayInput.trim();
    const nextTok = remoteTokenInput.trim();
    if (!nextUrl && !nextTok) {
      onToast("info", "请填写新的访问密钥或网关地址");
      return;
    }
    setRemoteBusy("update");
    try {
      const res = await api.updateRemote({
        vault_id: activeVault.id,
        gateway_url: nextUrl || undefined,
        token: nextTok || undefined,
        sync_clients: remoteSyncClients,
      });
      setRemoteTokenInput("");
      onToast(
        "success",
        `已更新「${activeVault.name}」（${res.uid} · ${res.token_masked}）${remoteSyncClients ? "，并同步至已安装 AI 工具" : ""}`,
      );
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setRemoteBusy("");
    }
  };

  // Layer-4 Memory state (current vault)
  const [memItems, setMemItems] = useState<MemoryItem[]>([]);
  const [memStatusFilter, setMemStatusFilter] = useState("active");
  const [memKindFilter, setMemKindFilter] = useState("all");
  const [memSortBy, setMemSortBy] = useState<"updated_desc" | "updated_asc" | "created_desc" | "created_asc" | "default">("updated_desc");
  const [memQ, setMemQ] = useState("");
  const [newKind, setNewKind] = useState<string>("auto");
  const [newText, setNewText] = useState("");
  const [newTriggers, setNewTriggers] = useState("");
  const [newWhy, setNewWhy] = useState("");
  const [newSources, setNewSources] = useState("");
  const [newTags, setNewTags] = useState("");
  const [showMemAdvanced, setShowMemAdvanced] = useState(false);
  const [memAiFilledText, setMemAiFilledText] = useState("");
  const [enrichingMemIds, setEnrichingMemIds] = useState<string[]>([]);
  const [memLintReport, setMemLintReport] = useState<MemoryLintReport | null>(null);
  const [memDreamReport, setMemDreamReport] = useState<MemoryDreamReport | null>(null);
  const [memBusy, setMemBusy] = useState<"" | "lint" | "dream" | "autofill" | "save">("");

  const activePendingCount = activeVault
    ? (activeVault.uncompiled_count || 0) + (activeVault.stale_count || 0)
    : 0;
  const activeUnsyncedCount =
    activeVault && activeVault.kind === "local" ? activeVault.unsynced_count || 0 : 0;
  const activeUnsyncedTooltip = activeVault
    ? formatUnsyncedTooltip(activeVault.unsynced_sample, activeUnsyncedCount)
    : undefined;
  const activeSummaryStatus = activeVault ? getVaultSummaryStatusText(activeVault) : null;

  // Load pending compilation file list for active local vault when pending > 0
  useEffect(() => {
    if (!activeVault || activeVault.kind !== "local" || activePendingCount === 0) {
      setCompilePlan(null);
      return;
    }
    let cancelled = false;
    void api
      .getCompilePlan(activeVault.id)
      .then((res) => {
        if (!cancelled) {
          setCompilePlan({
            vaultId: activeVault.id,
            uncompiled_sources: res.uncompiled_sources || [],
            stale_pages: res.stale_pages || [],
            cluster_count: res.cluster_count,
          });
        }
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [
    activeVault?.id,
    activeVault?.generation_id,
    activePendingCount,
    llmCompiler?.skip_csv,
    llmCompiler?.project_rollup,
  ]);

  const [cancellingJobId, setCancellingJobId] = useState("");
  const [startingCompileVid, setStartingCompileVid] = useState("");

  const handleStartCompile = async (vid: string) => {
    if (!llmCompiler?.ready) {
      onOpenAgentConfig();
      onToast("info", "请先填写大模型 API Key");
      return;
    }
    if (startingCompileVid === vid) return;
    setStartingCompileVid(vid);
    try {
      const job = await api.compileVaultAsync(vid);
      if (job.job_id && job.status === "running") {
        onTrackCompileJob(vid, job);
        onToast("info", "已开始用 AI 整理全部待处理文档，完成后会自动更新索引");
      } else {
        const resObj = (job.result || {}) as {
          skipped_reviewed_pages?: string[];
          skipped_missing_pages?: string[];
        };
        const skippedReviewed = Array.isArray(resObj.skipped_reviewed_pages)
          ? resObj.skipped_reviewed_pages
          : [];
        const skippedMissing = Array.isArray(resObj.skipped_missing_pages)
          ? resObj.skipped_missing_pages
          : [];
        if (skippedMissing.length > 0 && skippedReviewed.length > 0) {
          onToast(
            "info",
            `有 ${skippedMissing.length} 篇摘要的原始文档已删除无法自动更新，另有 ${skippedReviewed.length} 篇人工审阅页面受保护已跳过，其余均已整理完成`,
          );
        } else if (skippedMissing.length > 0) {
          onToast(
            "info",
            `有 ${skippedMissing.length} 篇摘要引用的原始文档已被删除，无法自动更新（可在知识库目录中检查或清理），其余文档均已整理完成`,
          );
        } else if (skippedReviewed.length > 0) {
          onToast(
            "info",
            `有 ${skippedReviewed.length} 篇已人工审阅 (status: reviewed) 页面受保护已跳过，其余文档均已整理完成`,
          );
        } else {
          onToast("info", "当前没有需要整理的新增或变更文档");
        }
        onRefresh();
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setStartingCompileVid((cur) => (cur === vid ? "" : cur));
    }
  };

  const handleCancelCompile = async (jobId: string) => {
    if (!jobId || cancellingJobId === jobId) return;
    setCancellingJobId(jobId);
    try {
      await api.cancelJob(jobId);
      onToast("info", "已请求停止整理，正在保存当前已完成页面并更新索引...");
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setCancellingJobId("");
    }
  };

  const inspectSelectedPath = async (p: string) => {
    setSelectedPath(p);
    setSubTab("structure");
    try {
      const info = await api.fsInspect(p);
      setInspected(info);
      setVaultIdInput(info.suggested_id);
      setVaultNameInput(info.suggested_name);
      setLayoutInput(info.detected_layout || "zh");
      setStorageModeInput(
        info.recommended_storage_mode || (info.kind === "existing_vault" ? "in_place" : "managed"),
      );
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleMountExternalFolder = async (folderPath: string) => {
    if (!activeVault) return;
    try {
      const res = await api.mountFolder({
        vault_id: activeVault.id,
        external_folder: folderPath,
      });
      if (res.compile_job?.job_id && res.compile_job.status === "running") {
        onTrackCompileJob(activeVault.id, res.compile_job);
        onToast("success", `已零拷贝挂载「${res.mount_name}」（原目录只读），正在后台整理并更新索引`);
      } else {
        onToast("success", `已零拷贝挂载「${res.mount_name}」（原目录只读）并更新搜索索引`);
      }
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleUnmountFolder = async (vaultId: string, mountName: string) => {
    try {
      await api.unmountFolder({
        vault_id: vaultId,
        mount_name: mountName,
        purge_mirrors: true,
      });
      onToast("info", `已取消挂载「${mountName}」（原文件夹不受任何影响）`);
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleRelinkSource = async (folderPath: string, mountName = "") => {
    if (!activeVault) return;
    try {
      const res = await api.relinkVault({
        vault_id: activeVault.id,
        new_source_dir: folderPath,
        ...(mountName ? { mount_name: mountName } : {}),
      });
      onToast(
        "success",
        mountName
          ? `已重定位挂载点「${mountName}」到新目录（历史索引已无缝复用）`
          : `已重定位主源目录至 ${res.new_path}（未变更文件 0 重复提取）`,
      );
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleOpenOrCopyPath = async (targetPath: string, label = "路径") => {
    if (!targetPath) return;
    if (isTauriRuntime()) {
      const opened = await openNativeDirectory(targetPath);
      if (opened) return;
    }
    const copied = await copyToClipboard(targetPath);
    if (copied) {
      onToast("info", `已复制${label}：${targetPath}`);
    }
  };

  const executeConfirmedRemove = async (v: VaultInfo, cleanupWs: boolean) => {
    try {
      const res = await api.removeVault(v.id, cleanupWs);
      if (res.archived_to) {
        onToast(
          "info",
          `已移除「${v.name}」（原始文件夹完好无损；已整理的知识库/记忆已备份至 ${res.archived_to}）`,
        );
      } else {
        onToast("info", `已移除「${v.name}」（本地原始文档不会被删除）`);
      }
      onRefresh();
      refreshIntegrationsStatus();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  useEffect(() => {
    if (openOnboardSignal > 0) {
      refreshIntegrationsStatus();
      setAddSourceModalOpen(true);
    }
  }, [openOnboardSignal]);

  useEffect(() => {
    let unlisten: (() => void) | null = null;
    void subscribeNativeFileDrop((paths) => {
      if (paths[0]) {
        void inspectSelectedPath(paths[0]);
        onToast("info", `已识别拖入目录: ${paths[0]}`);
      }
    }).then((fn) => {
      unlisten = fn;
    });
    return () => {
      unlisten?.();
    };
  }, []);

  const chooseFolder = async (
    mode: "onboard" | "mount" | "relink" = "onboard",
    mountName = "",
  ) => {
    setPickerMode(mode);
    setRelinkMountName(mountName);
    const title =
      mode === "mount"
        ? "选择要挂载到当前知识库的文件夹（只读零拷贝）"
        : mode === "relink"
          ? mountName
            ? `为挂载点「${mountName}」选择新位置`
            : "选择移动/改名后的原始文档文件夹"
          : "选择要添加的本地文件夹";
    if (isTauriRuntime()) {
      const p = await pickNativeDirectory(title);
      if (p) {
        if (mode === "mount") {
          await handleMountExternalFolder(p);
        } else if (mode === "relink") {
          await handleRelinkSource(p, mountName);
        } else {
          await inspectSelectedPath(p);
        }
      }
    } else {
      setPickerOpen(true);
    }
  };

  const handleOnboard = async () => {
    if (!selectedPath) return;
    setOnboarding(true);
    try {
      const res = await api.onboardVault({
        path: selectedPath,
        vault_id: vaultIdInput.trim(),
        name: vaultNameInput.trim(),
        layout: layoutInput,
        storage_mode: inspected?.kind === "existing_vault" ? "in_place" : storageModeInput,
        auto_compile: onboardAutoCompile,
      });

      const modeHint = res.storage_mode === "managed" ? "（原目录保持只读干净）" : "";
      if (res.compile_job?.job_id && res.compile_job.status === "running") {
        onTrackCompileJob(res.vault_id, res.compile_job);
        onToast("success", `知识库已添加${modeHint}，正在后台自动整理内容摘要`);
      } else if (onboardAutoCompile && !res.llm_ready && (res.uncompiled_count || 0) > 0) {
        onToast(
          "info",
          `知识库已添加${modeHint}（含 ${res.uncompiled_count} 篇待整理文档，配置顶部整理模型后即可自动整理）`,
        );
      } else {
        onToast("success", `知识库已添加${modeHint}并建立搜索索引`);
      }

      setSelectedPath("");
      setInspected(null);
      onRefresh();
      onSelectVault(res.vault_id);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setOnboarding(false);
    }
  };

  const handleAsyncSync = async (vid: string, force = false) => {
    try {
      const job = await api.syncVaultAsync(vid, force);
      if (job.job_id && job.status === "running") {
        onTrackSyncJob(vid, job);
      } else {
        onRefresh();
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleToggleWatch = async (v: VaultInfo) => {
    try {
      const res = await api.watchVault(v.id, !v.watching);
      onToast(
        "info",
        res.watching
          ? `已开启「${v.name}」自动监听，文件夹有变动时会自动更新索引`
          : `已关闭「${v.name}」自动监听`,
      );
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleLint = async (vid: string) => {
    try {
      const rep = await api.lintVault(vid);
      setLintReport({
        vaultId: vid,
        ok: rep.ok,
        error_count: rep.error_count,
        warning_count: rep.warning_count,
        errors: rep.errors || [],
      });
      if (rep.ok) {
        onToast("success", `文档完整性检查通过（0 个问题，${rep.warning_count} 条提醒）`);
      } else {
        onToast("error", `检查发现 ${rep.error_count} 处引用异常`);
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleRename = async () => {
    if (!renameTarget || !renameTarget.newId.trim()) return;
    try {
      const res = await api.renameVault(renameTarget.oldId, renameTarget.newId.trim(), true);
      onToast("success", `已更新标识为 '${res.new_id}'，并同步更新了已连接的 AI 工具`);
      setRenameTarget(null);
      onRefresh();
      refreshIntegrationsStatus();
      onSelectVault(res.new_id);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  // Load synonyms when switching to synonyms tab
  const loadSynonyms = async (vid: string) => {
    setSynLoading(true);
    try {
      const res = await api.getSynonyms(vid);
      setSynGroups(
        (res.groups || []).map((g) => ({
          canonical: g.canonical.join(", "),
          aliases: g.aliases.join(", "),
        })),
      );
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setSynLoading(false);
    }
  };

  const saveSynonyms = async () => {
    if (!activeVault) return;
    try {
      const payload = synGroups
        .map((g) => ({
          canonical: g.canonical
            .split(/[,，]/)
            .map((s) => s.trim())
            .filter(Boolean),
          aliases: g.aliases
            .split(/[,，]/)
            .map((s) => s.trim())
            .filter(Boolean),
        }))
        .filter((g) => g.canonical.length > 0 && g.aliases.length > 0);
      const res = await api.saveSynonyms(activeVault.id, payload);
      onToast("success", `已保存 ${res.count} 组同义词，搜索时将立即生效`);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  // Load Layer-4 Memory when switching to memory tab
  const loadMemory = async () => {
    if (!activeVault || !activeVault.capabilities.can_edit_memory) {
      setMemItems([]);
      return;
    }
    try {
      const res = await api.listMemory(activeVault.id, memStatusFilter, memKindFilter, memQ, "all", memSortBy);
      setMemItems(
        Array.isArray(res.items) ? res.items : Array.isArray(res.notes) ? res.notes : [],
      );
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  useEffect(() => {
    if (!activeVault) return;
    if (subTab === "synonyms" && activeVault.capabilities.can_edit_synonyms) {
      void loadSynonyms(activeVault.id);
    } else if (subTab === "memory") {
      void loadMemory();
    }
  }, [activeVault?.id, subTab, memStatusFilter, memKindFilter, memSortBy]);

  const handleAutofillMemory = async () => {
    const raw = newText.trim();
    if (!activeVault || !raw || !activeVault.capabilities.can_edit_memory) return;
    if (!llmCompiler?.ready) {
      onOpenAgentConfig();
      onToast("info", "请先配置整理大模型 API Key");
      return;
    }
    setMemBusy("autofill");
    try {
      const res = await api.autofillMemory({
        vault_id: activeVault.id,
        text: raw,
        existing_kind: newKind !== "auto" ? newKind : undefined,
      });
      setNewKind(res.kind);
      setNewTriggers((res.triggers || []).join(", "));
      setNewWhy(res.why || "");
      setNewTags((res.tags || []).join(", "));
      setMemAiFilledText(raw);
      setShowMemAdvanced(true);
      onToast(
        "success",
        `AI 已判断为「${MEMORY_KIND_LABELS[res.kind] || res.kind}」，生成 ${(res.triggers || []).length} 个触发词，可直接保存或微调`,
      );
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setMemBusy("");
    }
  };

  const handleCreateMemory = async () => {
    const rawText = newText.trim();
    if (!activeVault || !rawText || !activeVault.capabilities.can_edit_memory) return;
    const splitCsv = (raw: string) =>
      raw
        .split(/[,，]/)
        .map((s) => s.trim())
        .filter(Boolean);
    const vaultId = activeVault.id;
    const wasAutoKind = newKind === "auto";
    const effectiveKind = wasAutoKind ? "insight" : newKind;
    const manualTriggers = splitCsv(newTriggers);
    const manualTags = splitCsv(newTags);
    const alreadyAiFilled = memAiFilledText === rawText && !wasAutoKind;

    setMemBusy("save");
    try {
      const created = await api.createMemory({
        vault_id: vaultId,
        kind: effectiveKind,
        text: rawText,
        triggers: manualTriggers,
        why: newWhy.trim() || undefined,
        related_sources: splitCsv(newSources),
        tags: manualTags,
      });
      setNewKind("auto");
      setNewText("");
      setNewTriggers("");
      setNewWhy("");
      setNewSources("");
      setNewTags("");
      setShowMemAdvanced(false);
      setMemAiFilledText("");
      await loadMemory();
      onRefresh();

      const shouldAutoEnrich =
        !alreadyAiFilled && (wasAutoKind || manualTriggers.length === 0 || manualTags.length === 0);

      if (shouldAutoEnrich && llmCompiler?.ready && created.note_id) {
        onToast(
          "success",
          created.action === "merged"
            ? "已合并相似记忆，AI 正在自动补全..."
            : "已保存补充说明，AI 正在自动判断类型并补全触发词...",
        );
        const nid = created.note_id;
        setEnrichingMemIds((prev) => (prev.includes(nid) ? prev : [...prev, nid]));
        void api
          .enrichMemory({
            vault_id: vaultId,
            note_id: nid,
            auto_kind: wasAutoKind,
            auto_pinned: false,
            overwrite_existing: false,
          })
          .then(async (enriched) => {
            onToast(
              "success",
              `AI 补全完成：归类为「${MEMORY_KIND_LABELS[enriched.kind] || enriched.kind}」，触发词 ${(enriched.triggers || []).length} 个`,
            );
            await loadMemory();
            onRefresh();
          })
          .catch((err) => {
            const msg = err instanceof Error ? err.message : String(err);
            onToast("error", `记忆已保存，但 AI 自动补全失败：${msg}`);
          })
          .finally(() => {
            setEnrichingMemIds((prev) => prev.filter((id) => id !== nid));
          });
      } else if (wasAutoKind && !llmCompiler?.ready) {
        onToast("info", "已保存补充说明（配置整理大模型后可自动判断类型与触发词）");
      } else {
        onToast(
          "success",
          created.action === "merged" ? "已自动合并到相似记忆" : "已保存补充说明",
        );
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setMemBusy("");
    }
  };

  const handleMemoryLint = async () => {
    if (!activeVault) return;
    setMemBusy("lint");
    try {
      const rep = await api.lintMemory(activeVault.id, true);
      setMemLintReport(rep);
      setMemDreamReport(null);
      onToast(
        "success",
        `体检完成：活跃 ${rep.active_count} 条，过期归档 ${rep.expired_archived.length} 条，缺触发词 ${rep.thin_triggers_count} 条`,
      );
      await loadMemory();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setMemBusy("");
    }
  };

  const handleMemoryDream = async (dryRun: boolean) => {
    if (!activeVault) return;
    if (!llmCompiler?.ready) {
      onOpenAgentConfig();
      onToast("info", "请先配置整理大模型 API Key");
      return;
    }
    setMemBusy("dream");
    try {
      const rep = await api.dreamMemory(activeVault.id, dryRun);
      setMemDreamReport(rep);
      setMemLintReport(null);
      onToast(
        "success",
        dryRun
          ? `AI 整理预览：拟补充触发词 ${rep.enriched.length} 条，合并 ${rep.merged.length} 组`
          : `AI 整理完成：补充触发词 ${rep.enriched.length} 条，合并 ${rep.merged.length} 组`,
      );
      if (!dryRun) {
        await loadMemory();
        onRefresh();
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setMemBusy("");
    }
  };

  // Vault Call Distribution metrics
  const vaultCallMap = useMemo(() => {
    const m: Record<string, number> = {};
    for (const row of stats?.by_vault || []) {
      m[row.vault_id] = row.count;
    }
    return m;
  }, [stats]);

  const activeVaultCalls = activeVault ? vaultCallMap[activeVault.id] || 0 : 0;
  const globalTotals = useMemo(
    () => computeGlobalVaultTotals(vaults, syncJobs, compileJobs),
    [vaults, syncJobs, compileJobs],
  );
  const callDistribution = useMemo(
    () => buildVaultCallDistribution(vaults, stats?.by_vault, stats?.total_calls ?? 0),
    [vaults, stats],
  );

  const activeCompileJob = activeVault
    ? compileJobs[activeVault.id] || activeVault.compile_job || null
    : null;
  const activeSyncJob = activeVault
    ? syncJobs[activeVault.id] ||
      (activeVault.sync_job?.status === "running" ? activeVault.sync_job : null)
    : null;
  const isActiveSyncing = activeSyncJob?.status === "running";

  return (
    <div className="flex min-w-0 flex-1 flex-col overflow-hidden lg:flex-row">
      {/* Center Stage */}
      <main className="flex min-w-0 flex-1 flex-col overflow-y-auto bg-[var(--bg-surface)]">
        {/* Stage Header — Global Overview */}
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--border-default)] px-5 py-3.5">
          <div className="flex items-center gap-2.5">
            <Layers className="h-5 w-5 shrink-0 text-[var(--accent)]" />
            <div>
              <div className="flex flex-wrap items-center gap-2">
                <h1 className="text-[15px] font-bold text-[var(--ink-primary)]">
                  {vaults.length > 0 ? "知识库总览" : "我的知识库"}
                </h1>
                {vaults.length > 0 && (
                  <span className="rounded-md bg-[var(--bg-muted)] px-2 py-0.5 text-xs font-medium text-[var(--ink-secondary)]">
                    共 {globalTotals.vaultCount} 个库
                    {globalTotals.remoteCount > 0
                      ? `（本地 ${globalTotals.localCount} · 共享 ${globalTotals.remoteCount}）`
                      : ""}
                  </span>
                )}
                {globalTotals.syncingCount > 0 && (
                  <span className="inline-flex items-center gap-1 rounded-md bg-cyan-500/15 px-2 py-0.5 text-xs font-semibold text-cyan-700 ring-1 ring-cyan-400/50 dark:bg-cyan-500/20 dark:text-cyan-300 dark:ring-cyan-500/40">
                    <Loader2 className="h-3 w-3 animate-spin" />
                    {globalTotals.syncingCount} 个同步中
                  </span>
                )}
                {globalTotals.compilingCount > 0 && (
                  <span className="inline-flex items-center gap-1 rounded-md bg-[var(--accent-soft)] px-2 py-0.5 text-xs font-semibold text-[var(--accent)]">
                    <Loader2 className="h-3 w-3 animate-spin" />
                    {globalTotals.compilingCount} 个整理中
                  </span>
                )}
                {globalTotals.unsyncedCount > 0 && globalTotals.syncingCount === 0 && (
                  <span className="rounded-md bg-amber-100 px-2 py-0.5 text-xs font-semibold text-amber-900 dark:bg-amber-950/60 dark:text-amber-300">
                    待同步 {globalTotals.unsyncedCount} 项
                  </span>
                )}
                {globalTotals.pendingCompileCount > 0 && globalTotals.compilingCount === 0 && (
                  <span className="rounded-md bg-amber-100 px-2 py-0.5 text-xs font-semibold text-amber-900 dark:bg-amber-950/60 dark:text-amber-300">
                    待整理 {globalTotals.pendingCompileCount} 篇
                  </span>
                )}
              </div>
              <div className="mt-0.5 text-xs text-[var(--ink-muted)]">
                {vaults.length > 0
                  ? "汇总全部知识库的文档规模、索引状态与检索活跃度；在左侧或下方选择知识库即可在右侧查看单库详情与维护"
                  : "点击「添加知识库」即可接入本地文件夹、腾讯 ima、钉钉等文档来源"}
              </div>
            </div>
          </div>
        </div>

        <div className="space-y-4 p-5">
          {/* Global Vault Content Overview */}
          {vaults.length > 0 && (
            <section className="overflow-hidden rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-primary)] shadow-2xs">
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-4 py-2.5 text-xs">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="h-2 w-2 rounded-full bg-[var(--chart-http)]" />
                  <span className="font-semibold text-[var(--ink-primary)]">全部知识库总览</span>
                  {globalTotals.sourceBytes > 0 && (
                    <span
                      title={`全部原始资料 ${formatBytes(globalTotals.sourceBytes)}${globalTotals.workspaceBytes > 0 ? ` · 镜像与索引占用 ${formatBytes(globalTotals.workspaceBytes)}` : ""}`}
                      className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-0.5 font-mono text-[11px] text-[var(--ink-secondary)]"
                    >
                      资料总大小 {formatBytes(globalTotals.sourceBytes)}
                    </span>
                  )}
                </div>
                <div className="flex items-center gap-2">
                  <span className="text-[var(--ink-secondary)]">
                    近 24 小时总查询 {callDistribution.total} 次
                  </span>
                </div>
              </div>

              <div className="grid grid-cols-2 divide-x divide-y divide-[var(--border-subtle)] sm:grid-cols-4 sm:divide-y-0">
                <div className="p-3.5">
                  <div className="text-xs text-[var(--ink-muted)]">原始文档总计</div>
                  <div className="mt-1 font-disp text-2xl font-extrabold text-[var(--ink-primary)]">
                    {globalTotals.docs}
                  </div>
                  <div className="mt-0.5 truncate text-xs text-[var(--ink-muted)]">
                    共 {globalTotals.vaultCount} 个知识库
                    {globalTotals.sourceBytes > 0 ? ` · ${formatBytes(globalTotals.sourceBytes)}` : ""}
                  </div>
                  {globalTotals.unsyncedCount > 0 && (
                    <div className="mt-1.5 inline-flex max-w-full items-center gap-1 truncate rounded-md border border-amber-300/80 bg-amber-50 px-2 py-0.5 text-[11px] font-semibold text-amber-900 dark:border-amber-700/70 dark:bg-amber-950/60 dark:text-amber-300">
                      <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-amber-500" />
                      <span className="truncate">待同步 {globalTotals.unsyncedCount} 项</span>
                    </div>
                  )}
                </div>

                <div className="p-3.5">
                  <div className="text-xs text-[var(--ink-muted)]">AI 整理摘要</div>
                  <div className="mt-1 font-disp text-2xl font-extrabold text-[var(--ink-primary)]">
                    {globalTotals.wikiDocs}
                  </div>
                  <div
                    title={
                      globalTotals.pendingCompileCount === 0 && globalTotals.unsyncedCount === 0
                        ? "AI 会将同目录下多篇文档归并为综述摘要，并自动跳过图片、重复副本与无正文存根"
                        : undefined
                    }
                    className={`mt-0.5 truncate text-xs ${
                      globalTotals.pendingCompileCount === 0 && globalTotals.unsyncedCount > 0
                        ? "font-medium text-amber-700 dark:text-amber-400"
                        : "text-[var(--ink-muted)]"
                    }`}
                  >
                    {globalTotals.pendingCompileCount > 0
                      ? `${globalTotals.pendingCompileCount} 篇待整理`
                      : globalTotals.unsyncedCount > 0
                        ? `另有 ${globalTotals.unsyncedCount} 项待同步`
                        : "已全部覆盖（含目录归并）"}
                  </div>
                </div>

                <div className="p-3.5">
                  <div className="text-xs text-[var(--ink-muted)]">人工补充</div>
                  <div className="mt-1 font-disp text-2xl font-extrabold text-[var(--ink-primary)]">
                    {globalTotals.activeMemoryNotes}
                  </div>
                  <div className="mt-0.5 text-xs text-[var(--ink-muted)]">纠错与经验备注</div>
                </div>

                <div className="p-3.5">
                  <div className="text-xs text-[var(--ink-muted)]">可检索段落</div>
                  <div className="mt-1 font-disp text-2xl font-extrabold text-[var(--chart-http)]">
                    {globalTotals.sections}
                  </div>
                  <div className="mt-0.5 text-xs text-[var(--ink-muted)]">已建索引，支持快速搜索</div>
                </div>
              </div>

              {/* Cross-Vault Call Share Bar (hides zero-query vaults, accounts for unmatched calls) */}
              {vaults.length > 1 && callDistribution.total > 0 && (
                <div className="border-t border-[var(--border-subtle)] bg-[var(--chart-plot-bg)] px-4 py-2.5">
                  <div className="mb-1.5 flex items-center justify-between text-xs text-[var(--ink-muted)]">
                    <span>各知识库近 24 小时查询占比</span>
                    <span className="font-mono">总计 {callDistribution.total} 次</span>
                  </div>
                  <div className="flex h-2 w-full overflow-hidden rounded-full bg-[var(--bg-muted)]">
                    {callDistribution.activeItems.map((item, idx) => {
                      const palette = ["#1A56DB", "#0891B2", "#D97706", "#10B981", "#6366F1", "#EC4899"];
                      const bgColor = item.isOther ? "#64748B" : palette[idx % palette.length];
                      return (
                        <div
                          key={item.id}
                          style={{
                            width: `${Math.max(item.pct, 4)}%`,
                            backgroundColor: bgColor,
                          }}
                          title={`${item.name}: ${item.count} 次`}
                        />
                      );
                    })}
                  </div>
                  <div className="mt-1.5 flex flex-wrap items-center gap-x-4 gap-y-1.5 text-xs text-[var(--ink-secondary)]">
                    {callDistribution.activeItems.map((item, idx) => {
                      const palette = ["#1A56DB", "#0891B2", "#D97706", "#10B981", "#6366F1", "#EC4899"];
                      const dotColor = item.isOther ? "#64748B" : palette[idx % palette.length];
                      if (item.isOther) {
                        return (
                          <span
                            key={item.id}
                            title="不归属单个现存知识库的调用（如跨库、记忆或已移除知识库）"
                            className="inline-flex items-center gap-1.5"
                          >
                            <span
                              className="h-2 w-2 rounded-full"
                              style={{ backgroundColor: dotColor }}
                            />
                            <span className="font-medium text-[var(--ink-secondary)]">{item.name}</span>
                            <span className="font-mono text-[var(--ink-muted)]">{item.count}</span>
                          </span>
                        );
                      }
                      return (
                        <button
                          key={item.id}
                          type="button"
                          onClick={() => onSelectVault(item.id)}
                          className={`inline-flex items-center gap-1.5 rounded px-1 py-0.5 transition-colors hover:bg-[var(--bg-muted)] ${
                            activeVault?.id === item.id ? "bg-[var(--accent-soft)]/70" : ""
                          }`}
                        >
                          <span
                            className="h-2 w-2 rounded-full"
                            style={{ backgroundColor: dotColor }}
                          />
                          <span className="font-semibold text-[var(--ink-primary)]">{item.name}</span>
                          <span className="font-mono text-[var(--ink-muted)]">{item.count}</span>
                        </button>
                      );
                    })}
                    {callDistribution.zeroCount > 0 && (
                      <span className="rounded-full bg-[var(--bg-muted)] px-2 py-0.5 text-[11px] text-[var(--ink-muted)]">
                        另有 {callDistribution.zeroCount} 个库暂无查询
                      </span>
                    )}
                  </div>
                </div>
              )}
            </section>
          )}

          {/* Configured Source Categories Quick-Access Bar */}
          {configuredSources.length > 0 && (
            <section
              aria-label="已接入来源"
              className="flex flex-wrap items-center gap-2 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-subtle)]/65 px-3 py-2"
            >
              <span className="mr-1 text-[11px] font-semibold tracking-wide text-[var(--ink-muted)]">
                已接入来源
              </span>
              {configuredSources.map((chip) => {
                const isAttention = chip.tone === "attention";
                const iconEl =
                  chip.id === "dingtalk" ? (
                    <MessagesSquare className="h-3.5 w-3.5 text-cyan-600 dark:text-cyan-300" />
                  ) : chip.id === "nas" ? (
                    <HardDrive className="h-3.5 w-3.5 text-slate-600 dark:text-slate-300" />
                  ) : chip.id === "svn" ? (
                    <GitBranch className="h-3.5 w-3.5 text-amber-600 dark:text-amber-300" />
                  ) : chip.id === "feishu" ? (
                    <BookOpen className="h-3.5 w-3.5 text-indigo-600 dark:text-indigo-300" />
                  ) : (
                    <CloudDownload className="h-3.5 w-3.5 text-sky-600 dark:text-sky-300" />
                  );
                return (
                  <button
                    key={chip.id}
                    type="button"
                    onClick={() => openConfiguredSourceModal(chip.id)}
                    title={
                      chip.detail
                        ? `${chip.detail} · 点击管理账号与同步配置`
                        : "点击管理账号、连接与同步配置"
                    }
                    className={`group inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-xs transition-colors ${
                      isAttention
                        ? "border-amber-400/70 bg-amber-500/10 text-amber-900 hover:border-amber-500 dark:border-amber-500/50 dark:bg-amber-500/15 dark:text-amber-200"
                        : "border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-primary)] hover:border-[var(--accent)] hover:bg-[var(--accent-soft)]/35"
                    }`}
                  >
                    {iconEl}
                    <span className="font-semibold">{chip.name}</span>
                    <span
                      className={`rounded-full px-1.5 py-0.5 text-[10px] font-medium leading-none ${
                        isAttention
                          ? "bg-amber-500/20 text-amber-800 dark:text-amber-200"
                          : "bg-[var(--bg-muted)] text-[var(--ink-secondary)]"
                      }`}
                    >
                      {chip.summary}
                    </span>
                    <Settings2 className="h-3 w-3 text-[var(--ink-muted)] opacity-70 transition-colors group-hover:text-[var(--accent)] group-hover:opacity-100" />
                  </button>
                );
              })}
              <span className="ml-auto hidden text-[11px] text-[var(--ink-muted)] xl:inline">
                点击类别管理多台服务器、仓库账号与同步
              </span>
            </section>
          )}

          {/* Vault-Scoped Sub-Navigation Bar */}
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-subtle)] pb-3">
            <div className="flex flex-wrap items-center rounded-lg border border-[var(--border-default)] bg-[var(--bg-muted)] p-0.5">
              {(
                [
                  { id: "structure", label: "文件夹与目录" },
                  { id: "memory", label: `补充与纠错 (${activeVault?.active_memory_notes ?? 0})` },
                  { id: "synonyms", label: "同义词表" },
                ] as { id: VaultSubTab; label: string }[]
              ).map((t) => (
                <button
                  key={t.id}
                  type="button"
                  onClick={() => setSubTab(t.id)}
                  className={`inline-flex items-center gap-1.5 rounded-[6px] px-3 py-1 text-xs font-semibold ${
                    subTab === t.id
                      ? "bg-[var(--bg-surface)] text-[var(--ink-primary)] shadow-2xs"
                      : "bg-transparent text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                  }`}
                >
                  <span>{t.label}</span>
                </button>
              ))}
            </div>

            <div className="flex flex-wrap items-center gap-2">
              {activeVault &&
                activeVault.kind !== "remote" &&
                activeVault.source_type !== "ima" &&
                activeVault.source_type !== "nas" &&
                activeVault.source_type !== "svn" &&
                activeVault.source_type !== "feishu" &&
                !isDingTalkSourceType(activeVault.source_type) && (
                <>
                  <button
                    type="button"
                    onClick={() => {
                      setImportUrlResult(null);
                      setImportUrlOpen(true);
                    }}
                    title="批量粘贴网页或微信公众号链接，自动提取正文转 Markdown 并去重入库"
                    className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs font-semibold text-[var(--ink-primary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                  >
                    <Globe className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400" /> 粘贴链接入库
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setImportContentResult(null);
                      setImportContentOpen(true);
                    }}
                    title="直接粘贴网页 HTML 源码或 Markdown 正文安全清洗入库"
                    className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs font-semibold text-[var(--ink-primary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                  >
                    <FileText className="h-3.5 w-3.5 text-indigo-600 dark:text-indigo-400" /> 粘贴内容入库
                  </button>
                </>
              )}
              <button
                type="button"
                onClick={() => {
                  refreshIntegrationsStatus();
                  setAddSourceModalOpen(true);
                }}
                title={
                  sourceNeedsAttention
                    ? "有数据源待完成配置，点击查看或添加知识库"
                    : "选择来源添加知识库"
                }
                className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3 py-1.5 text-xs font-semibold text-white hover:bg-[var(--accent-hover)]"
              >
                <Plus className="h-3.5 w-3.5" />
                <span>添加知识库</span>
                {sourceNeedsAttention && (
                  <span className="h-2 w-2 rounded-full bg-amber-300" aria-hidden="true" />
                )}
              </button>
            </div>
          </div>

          {/* Pending Onboard Inspector Banner */}
          {selectedPath && inspected && (
            <div className="rounded-xl border border-[var(--accent)]/45 bg-[var(--accent-soft)]/55 p-4">
              <div className="flex items-center justify-between">
                <div className="text-[14px] font-bold text-[var(--ink-primary)]">
                  {inspected.kind === "existing_vault"
                    ? `接入已有知识库（检测到 ${inspected.file_count ?? inspected.loose_total ?? 0} 个文档）`
                    : `添加本地文件夹（检测到 ${inspected.file_count ?? inspected.loose_total ?? 0} 个文档）`}
                </div>
                <button
                  type="button"
                  onClick={() => {
                    setSelectedPath("");
                    setInspected(null);
                  }}
                  className="rounded p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-surface)]"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
              <div className="mt-1 truncate font-mono text-xs text-[var(--ink-secondary)]">
                {selectedPath}
              </div>

              <div className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-3">
                <div>
                  <label className="mb-1 block text-xs font-medium text-[var(--ink-secondary)]">
                    显示名称
                  </label>
                  <input
                    value={vaultNameInput}
                    onChange={(e) => setVaultNameInput(e.target.value)}
                    className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-xs font-medium text-[var(--ink-secondary)]">
                    标识名 (英文 ID)
                  </label>
                  <input
                    value={vaultIdInput}
                    onChange={(e) => setVaultIdInput(e.target.value)}
                    className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-xs font-medium text-[var(--ink-secondary)]">
                    内部目录命名
                  </label>
                  <select
                    value={layoutInput}
                    onChange={(e) => setLayoutInput(e.target.value)}
                    className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--ink-primary)]"
                  >
                    <option value="zh">中文目录（推荐）</option>
                    <option value="en">英文目录</option>
                  </select>
                </div>
              </div>

              {/* Storage Mode Selection */}
              {inspected.kind === "existing_vault" ? (
                <div className="mt-3 rounded-xl border border-emerald-300/70 bg-emerald-50/70 px-3.5 py-2 text-xs text-emerald-900 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-200">
                  检测到该目录已是完整的知识库工作区，将直接原地接入，保留原有目录结构与历史数据。
                </div>
              ) : (
                <div className="mt-3 grid grid-cols-1 gap-2 sm:grid-cols-2">
                  <label
                    className={`flex cursor-pointer items-start gap-2.5 rounded-xl border p-3 text-xs ${
                      storageModeInput === "managed"
                        ? "border-[var(--accent)] bg-[var(--bg-surface)] shadow-2xs"
                        : "border-[var(--border-default)] bg-[var(--bg-surface)]/70 hover:border-[var(--border-strong)]"
                    }`}
                  >
                    <input
                      type="radio"
                      name="onboardStorageMode"
                      checked={storageModeInput === "managed"}
                      onChange={() => setStorageModeInput("managed")}
                      className="mt-0.5"
                    />
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-1.5 font-bold text-[var(--ink-primary)]">
                        <span>零侵入托管模式</span>
                        <span className="rounded bg-emerald-100 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300">
                          推荐
                        </span>
                      </div>
                      <p className="mt-0.5 leading-relaxed text-[var(--ink-muted)]">
                        不移动、不改写原文件夹任何内容；索引与 AI 知识库存放在{" "}
                        <code className="font-mono">{vaultsDir || "~/.wiki-context/vaults"}</code>
                      </p>
                    </div>
                  </label>
                  <label
                    className={`flex cursor-pointer items-start gap-2.5 rounded-xl border p-3 text-xs ${
                      storageModeInput === "in_place"
                        ? "border-[var(--accent)] bg-[var(--bg-surface)] shadow-2xs"
                        : "border-[var(--border-default)] bg-[var(--bg-surface)]/70 hover:border-[var(--border-strong)]"
                    }`}
                  >
                    <input
                      type="radio"
                      name="onboardStorageMode"
                      checked={storageModeInput === "in_place"}
                      onChange={() => setStorageModeInput("in_place")}
                      className="mt-0.5"
                    />
                    <div className="min-w-0">
                      <div className="font-bold text-[var(--ink-primary)]">原地自包含模式</div>
                      <p className="mt-0.5 leading-relaxed text-[var(--ink-muted)]">
                        在所选文件夹内创建 史料 / 知识库 / 记忆 等目录（适合随身移动硬盘或独立 Git 仓库）
                      </p>
                    </div>
                  </label>
                </div>
              )}

              {/* Global Agent Auto-Compile Link */}
              <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] px-3.5 py-2.5 text-xs">
                <label className="flex cursor-pointer items-center gap-2 font-semibold text-[var(--ink-primary)]">
                  <input
                    type="checkbox"
                    checked={onboardAutoCompile}
                    onChange={(e) => setOnboardAutoCompile(e.target.checked)}
                  />
                  <Sparkles className="h-3.5 w-3.5 text-[var(--accent)]" />
                  添加后自动用大模型整理文档并更新索引
                </label>

                {llmCompiler?.ready ? (
                  <button
                    type="button"
                    onClick={onOpenAgentConfig}
                    className="rounded-md bg-emerald-50 px-2 py-0.5 font-mono text-emerald-700 hover:underline dark:bg-emerald-950/60 dark:text-emerald-300"
                  >
                    当前模型: {llmCompiler.model}
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={onOpenAgentConfig}
                    className="rounded-md bg-amber-100 px-2.5 py-0.5 font-semibold text-amber-900 hover:underline dark:bg-amber-950/60 dark:text-amber-300"
                  >
                    配置整理模型
                  </button>
                )}
              </div>

              <div className="mt-3 flex justify-end gap-2">
                <button
                  type="button"
                  onClick={() => {
                    setSelectedPath("");
                    setInspected(null);
                  }}
                  className="rounded-lg px-3 py-1.5 text-xs font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-surface)]"
                >
                  取消
                </button>
                <button
                  type="button"
                  disabled={onboarding}
                  onClick={() => void handleOnboard()}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-4 py-1.5 text-xs font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                >
                  {onboarding ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <Check className="h-3.5 w-3.5" />
                  )}
                  {onboardAutoCompile && llmCompiler?.ready ? "确认添加并整理" : "确认添加"}
                </button>
              </div>
            </div>
          )}

          {/* SUB-TAB 1: STRUCTURE & VAULT ROSTER */}
          {subTab === "structure" && (() => {
            const renderVaultCard = (v: VaultInfo) => {
              const vSyncJob =
                syncJobs[v.id] ||
                (v.sync_job?.status === "running" ? v.sync_job : undefined);
              const isSyncing = vSyncJob?.status === "running";
              const vCompileJob = compileJobs[v.id] || v.compile_job;
              const isCompiling = vCompileJob?.status === "running";
              const pendingCnt = (v.uncompiled_count || 0) + (v.stale_count || 0);
              const unsyncedCnt = v.kind === "local" ? v.unsynced_count || 0 : 0;
              const unsyncedTip =
                unsyncedCnt > 0
                  ? formatUnsyncedTooltip(v.unsynced_sample, unsyncedCnt)
                  : undefined;
              const selected = v.id === activeVault?.id;
              const isRemoteDisconnected = v.kind === "remote" && Boolean(v.disconnected);
              const isRemoteRevoked =
                v.kind === "remote" && !v.disconnected && Boolean(v.access_revoked);
              const { createdAt, updatedAt } = resolveVaultTimestamps(v);
              return (
                <div
                  key={v.id}
                  onClick={() => onSelectVault(v.id)}
                  className={`cursor-pointer rounded-xl border p-4 transition-colors ${
                    isSyncing
                      ? selected
                        ? "border-cyan-500 bg-cyan-50/85 ring-1 ring-cyan-400/50 dark:border-cyan-400 dark:bg-cyan-950/45 dark:ring-cyan-500/40"
                        : "border-cyan-400/85 bg-cyan-50/55 hover:border-cyan-500 hover:bg-cyan-50/80 dark:border-cyan-500/60 dark:bg-cyan-950/30 dark:hover:bg-cyan-950/45"
                      : selected
                        ? "border-[var(--accent)] bg-[var(--accent-soft)]/45"
                        : "border-[var(--border-default)] bg-[var(--bg-subtle)] hover:border-[var(--border-strong)] hover:bg-[var(--bg-surface)]"
                  } ${isRemoteDisconnected || isRemoteRevoked ? "opacity-75" : ""}`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="truncate text-[14px] font-bold text-[var(--ink-primary)]">
                          {v.name}
                        </span>
                        {v.kind === "remote" && (
                          <span className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded bg-[var(--bg-muted)] px-1.5 py-0.5 text-[10.5px] font-medium text-[var(--ink-secondary)]">
                            <Server className="h-3 w-3 opacity-75" />
                            {formatRemoteHostBadge(v)}
                          </span>
                        )}
                        {v.kind === "local" && (v.enrich_pending_count || 0) > 0 && (
                          <span className="shrink-0 whitespace-nowrap rounded bg-violet-500/15 px-1.5 py-0.5 text-[11px] font-semibold text-violet-700 dark:text-violet-300">
                            视觉/OCR 队列 · {v.enrich_pending_count} 份待识别
                          </span>
                        )}
                              {v.kind === "local" && v.source_type === "ima" && (
                                <span className="shrink-0 whitespace-nowrap rounded bg-sky-500/15 px-1.5 py-0.5 text-[11px] font-semibold text-sky-700 dark:text-sky-300">
                                  ima 只读同步
                                </span>
                              )}
                              {v.kind === "local" && v.source_type === "nas" && (
                                <span className="shrink-0 whitespace-nowrap rounded bg-slate-500/15 px-1.5 py-0.5 text-[11px] font-semibold text-slate-700 dark:bg-slate-500/25 dark:text-slate-200">
                                  NAS 只读同步
                                </span>
                              )}
                              {v.kind === "local" && v.source_type === "svn" && (
                                <span className="shrink-0 whitespace-nowrap rounded bg-amber-500/15 px-1.5 py-0.5 text-[11px] font-semibold text-amber-800 dark:text-amber-300">
                                  SVN 只读同步{v.svn_revision ? ` · r${v.svn_revision}` : ""}
                                </span>
                              )}
                              {v.kind === "local" && v.source_type === "feishu" && (
                                <span className="shrink-0 whitespace-nowrap rounded bg-indigo-500/15 px-1.5 py-0.5 text-[11px] font-semibold text-indigo-700 dark:bg-indigo-500/25 dark:text-indigo-300">
                                  飞书只读同步
                                </span>
                              )}
                              {v.kind === "local" && isDingTalkSourceType(v.source_type) && (() => {
                                const dtConn = dingtalkConnectedMap.get(v.id);
                                const pMeta = getPrivacyBadgeMeta(
                                  dtConn?.sensitive ?? v.sensitive,
                                  dtConn?.llm_egress ?? v.llm_egress,
                                );
                                return (
                                  <>
                                    <span className="shrink-0 whitespace-nowrap rounded bg-cyan-500/15 px-1.5 py-0.5 text-[11px] font-semibold text-cyan-700 dark:text-cyan-300">
                                      {getDingTalkBadgeLabel(v.source_type)}
                                    </span>
                                    {pMeta.mode !== "off" && (
                                      <span
                                        className={`shrink-0 whitespace-nowrap rounded px-1.5 py-0.5 text-[10.5px] font-semibold ${
                                          pMeta.mode === "forbid"
                                            ? "bg-rose-100 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300"
                                            : "bg-amber-100 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300"
                                        }`}
                                      >
                                        {pMeta.shortLabel}
                                      </span>
                                    )}
                                  </>
                                );
                              })()}
                              {v.kind === "local" &&
                                v.storage_mode === "managed" &&
                                v.source_type !== "ima" &&
                                v.source_type !== "nas" &&
                                v.source_type !== "svn" &&
                                v.source_type !== "feishu" &&
                                !isDingTalkSourceType(v.source_type) && (
                                <span className="shrink-0 whitespace-nowrap rounded bg-[var(--accent-soft)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--accent)]">
                                  原目录只读
                                </span>
                              )}
                              {v.kind === "local" && v.source_available === false && (
                                <span className="shrink-0 whitespace-nowrap rounded bg-rose-100 px-1.5 py-0.5 text-[11px] font-semibold text-rose-700 dark:bg-rose-950/60 dark:text-rose-300">
                                  源目录离线
                                </span>
                              )}
                              {isSyncing ? (
                                <span className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded bg-cyan-600 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-white shadow-xs dark:bg-cyan-500 dark:text-slate-950">
                                  <Loader2 className="h-3 w-3 animate-spin" />
                                  {formatSyncProgressLabel(vSyncJob)}
                                </span>
                              ) : (
                                unsyncedCnt > 0 && (
                                  <span
                                    title={unsyncedTip}
                                    className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded bg-amber-100 px-1.5 py-0.5 font-mono text-xs font-semibold text-amber-800 ring-1 ring-amber-300/70 dark:bg-amber-950/60 dark:text-amber-300 dark:ring-amber-700/60"
                                  >
                                    <span className="h-1.5 w-1.5 rounded-full bg-amber-500" />
                                    待同步 {unsyncedCnt} 项
                                  </span>
                                )
                              )}
                              {isCompiling ? (
                                <span className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded bg-[var(--accent-soft)] px-1.5 py-0.5 text-xs font-semibold text-[var(--accent)]">
                                  <Loader2 className="h-3 w-3 animate-spin" />
                                  整理中
                                </span>
                              ) : (
                                v.kind === "local" &&
                                pendingCnt > 0 &&
                                !isSyncing && (
                                  <span className="shrink-0 whitespace-nowrap rounded bg-amber-100 px-1.5 py-0.5 font-mono text-xs font-semibold text-amber-800 dark:bg-amber-950/60 dark:text-amber-300">
                                    待整理 {pendingCnt}
                                  </span>
                                )
                              )}
                            </div>
                            <div className="mt-1 truncate font-mono text-xs text-[var(--ink-muted)]">
                              {v.kind === "remote" ? v.gateway_url : v.sources_path || v.path}
                            </div>
                            {v.kind === "local" && (v.source_mounts?.length || 0) > 0 && (
                              <div className="mt-0.5 text-[11px] text-[var(--ink-muted)]">
                                另挂载 {v.source_mounts?.length} 个外部文件夹
                              </div>
                            )}
                          </div>
                          <span
                            title={
                              v.kind === "remote" && v.disconnected
                                ? "已手动断开，可随时一键重连"
                                : v.kind === "remote" && v.access_revoked
                                  ? v.access_revoked_reason || v.online_error || "服务端已收回访问权限"
                                  : v.kind === "remote" && !v.ready
                                    ? v.online_error || "连接异常"
                                    : undefined
                            }
                            className={`shrink-0 rounded-md px-2 py-0.5 text-xs font-medium ${
                              isSyncing
                                ? "bg-cyan-500/15 text-cyan-800 dark:bg-cyan-500/20 dark:text-cyan-200"
                                : v.kind === "remote"
                                  ? v.disconnected
                                    ? "bg-slate-100 text-slate-600 dark:bg-slate-800/80 dark:text-slate-400"
                                    : v.access_revoked
                                      ? "bg-amber-100 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300"
                                      : v.ready
                                        ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                                        : "bg-rose-50 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300"
                                  : v.ready
                                    ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300"
                                    : "bg-amber-50 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300"
                            }`}
                          >
                            {isSyncing
                              ? v.docs > 0
                                ? `${v.docs} 篇 · 同步更新中`
                                : "正在同步中"
                              : v.kind === "remote"
                                ? v.disconnected
                                  ? "已断开"
                                  : v.access_revoked
                                    ? "权限已收回"
                                    : v.ready
                                      ? `共享库 · ${v.docs} 篇`
                                      : "连接异常"
                                : `${v.docs} 篇文档 · ${v.wiki_docs} 篇整理`}
                          </span>
                        </div>

                        {isSyncing && vSyncJob && (() => {
                          const sDone = Math.max(0, vSyncJob.progress?.done ?? 0);
                          const sTotal = Math.max(0, vSyncJob.progress?.total ?? 0);
                          const sPct = sTotal > 0 ? Math.min(100, Math.round((sDone / Math.max(1, sTotal)) * 100)) : 0;
                          const sElapsed = formatElapsedDuration(vSyncJob.started_at, syncNowMs);
                          const sLeftText = `${formatSyncPhase(vSyncJob.progress?.phase)}${
                            vSyncJob.progress?.current ? `：${vSyncJob.progress.current}` : ""
                          }`;
                          const sRightBase =
                            sTotal > 0
                              ? `${sDone}/${sTotal} (${sPct}%)`
                              : sDone > 0
                                ? `已扫描 ${sDone} 项`
                                : "处理中...";
                          return (
                            <div className="mt-2.5 space-y-1">
                              <div className="flex items-center justify-between gap-2 text-[11px] text-cyan-800 dark:text-cyan-200">
                                <span className="min-w-0 truncate" title={sLeftText}>
                                  {sLeftText}
                                </span>
                                <span className="shrink-0 whitespace-nowrap font-mono font-semibold">
                                  {sRightBase}
                                  {sElapsed ? ` · 已用 ${sElapsed}` : ""}
                                </span>
                              </div>
                              <div className="h-1.5 w-full overflow-hidden rounded-full bg-cyan-200/70 dark:bg-cyan-900/60">
                                {sTotal > 0 ? (
                                  <div
                                    className="h-full rounded-full bg-cyan-500 transition-all duration-300"
                                    style={{ width: `${Math.min(100, Math.max(4, sPct))}%` }}
                                  />
                                ) : (
                                  <div className="h-full w-2/5 animate-pulse rounded-full bg-cyan-500" />
                                )}
                              </div>
                            </div>
                          );
                        })()}

                        <div className="mt-2.5 flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-[var(--ink-muted)]">
                          <span
                            className="inline-flex items-center gap-1 whitespace-nowrap"
                            title={
                              updatedAt
                                ? `最新更新时间：${formatShanghaiDateTime(updatedAt)}（上海时间）`
                                : "暂无更新记录"
                            }
                          >
                            <Clock className="h-3 w-3 shrink-0 opacity-75" />
                            <span>最新更新</span>
                            <span className="font-mono text-[var(--ink-secondary)]">
                              {formatShanghaiDateTime(updatedAt)}
                            </span>
                          </span>
                          <span
                            className="inline-flex items-center gap-1 whitespace-nowrap"
                            title={
                              createdAt
                                ? `创建时间：${formatShanghaiDateTime(createdAt)}（上海时间）`
                                : "暂无创建时间记录"
                            }
                          >
                            <span>创建时间</span>
                            <span className="font-mono text-[var(--ink-secondary)]">
                              {formatShanghaiDateTime(createdAt)}
                            </span>
                          </span>
                        </div>

                        <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border-subtle)] pt-2.5 text-xs">
                          <div
                            className="flex flex-wrap items-center gap-1.5"
                            onClick={(e) => e.stopPropagation()}
                          >
                            {v.capabilities.can_sync && (
                              <button
                                type="button"
                                disabled={isSyncing}
                                title={unsyncedTip}
                                onClick={() => void handleAsyncSync(v.id, false)}
                                className={`inline-flex items-center gap-1 rounded-md border px-2.5 py-1 disabled:opacity-70 ${
                                  isSyncing
                                    ? "border-cyan-400/70 bg-cyan-500/15 font-semibold text-cyan-800 dark:border-cyan-500/60 dark:text-cyan-200"
                                    : unsyncedCnt > 0
                                      ? "border-amber-400 bg-amber-500 font-semibold text-white shadow-xs hover:bg-amber-600 dark:border-amber-500 dark:bg-amber-600 dark:hover:bg-amber-500"
                                      : "border-[var(--border-default)] bg-[var(--bg-surface)] font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                                }`}
                              >
                                <RefreshCw
                                  className={`h-3 w-3 ${
                                    isSyncing ? "animate-spin text-cyan-600 dark:text-cyan-300" : ""
                                  }`}
                                />
                                {isSyncing ? "同步中" : unsyncedCnt > 0 ? `同步 (${unsyncedCnt})` : "更新索引"}
                              </button>
                            )}
                            {v.capabilities.can_watch && (
                              <button
                                type="button"
                                onClick={() => void handleToggleWatch(v)}
                                className={`inline-flex items-center gap-1 rounded-md border px-2.5 py-1 font-medium ${
                                  v.watching
                                    ? "border-emerald-300 bg-emerald-50 text-emerald-800 dark:border-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300"
                                    : "border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                                }`}
                              >
                                <Eye className="h-3 w-3" />
                                {v.watching ? "自动监听中" : "开启自动监听"}
                              </button>
                            )}
                            {v.kind === "remote" && (isRemoteDisconnected || isRemoteRevoked) ? (
                              <button
                                type="button"
                                disabled={Boolean(remoteBusy)}
                                onClick={() => void handleReconnectRemote(v)}
                                className="inline-flex items-center gap-1 rounded-md bg-[var(--accent)] px-2.5 py-1 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                              >
                                {remoteBusy === "reconnect" ? (
                                  <Loader2 className="h-3 w-3 animate-spin" />
                                ) : isRemoteRevoked ? (
                                  <RefreshCw className="h-3 w-3" />
                                ) : (
                                  <Link2 className="h-3 w-3" />
                                )}
                                {isRemoteRevoked ? "重新检测" : "一键重连"}
                              </button>
                            ) : (
                              <button
                                type="button"
                                onClick={() => onOpenPlayground(v.id)}
                                className="rounded-md bg-[var(--accent-soft)] px-2.5 py-1 font-semibold text-[var(--accent)] hover:opacity-90"
                              >
                                去问答与检索
                              </button>
                            )}
                          </div>

                          <div
                            className="flex items-center gap-1"
                            onClick={(e) => e.stopPropagation()}
                          >
                            <button
                              type="button"
                              onClick={() => setRenameTarget({ oldId: v.id, newId: v.id })}
                              className="rounded p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-surface)] hover:text-[var(--ink-primary)]"
                              title="重命名"
                            >
                              <Edit3 className="h-3.5 w-3.5" />
                            </button>
                            {getVaultCardRemoteAction(v) === "disconnect" ? (
                              <button
                                type="button"
                                disabled={Boolean(remoteBusy)}
                                onClick={() => void handleDisconnectRemote(v)}
                                className="rounded p-1 text-[var(--ink-muted)] hover:bg-rose-50 hover:text-rose-600 dark:hover:bg-rose-950/50 dark:hover:text-rose-400 disabled:opacity-50"
                                title="断开连接（置灰保留，可随时一键重连）"
                              >
                                <Unlink className="h-3.5 w-3.5" />
                              </button>
                            ) : (
                              <button
                                type="button"
                                onClick={() => setRemoveTarget(v)}
                                className="rounded p-1 text-[var(--ink-muted)] hover:bg-rose-50 hover:text-rose-600 dark:hover:bg-rose-950/50 dark:hover:text-rose-400"
                                title={v.kind === "remote" ? "彻底移除远程共享库" : "移除知识库"}
                              >
                                <Trash2 className="h-3.5 w-3.5" />
                              </button>
                            )}
                          </div>
                        </div>
                      </div>
              );
            };

            return (
              <div className="space-y-5">
                {localVaults.length > 0 && (
                  <div>
                    <div className="mb-2.5 flex items-center justify-between">
                      <h2 className="text-[13px] font-bold text-[var(--ink-primary)]">
                        本地知识库
                      </h2>
                      <span className="text-xs text-[var(--ink-muted)]">
                        共 {localVaults.length} 个（支持直接拖入文件夹添加）
                      </span>
                    </div>
                    <div className="grid grid-cols-1 gap-3 xl:grid-cols-2">
                      {localVaults.map(renderVaultCard)}
                    </div>
                  </div>
                )}

                {remoteHostGroups.length > 0 && (
                  <div className="space-y-3">
                    <div className="flex items-center justify-between">
                      <h2 className="flex items-center gap-1.5 text-[13px] font-bold text-[var(--ink-primary)]">
                        <Server className="h-4 w-4 text-[var(--accent)]" />
                        远程共享知识库
                      </h2>
                      <span className="text-xs text-[var(--ink-muted)]">
                        {remoteHostGroups.length} 台主机 ·{" "}
                        {remoteHostGroups.reduce((acc, g) => acc + g.vaults.length, 0)} 个库
                      </span>
                    </div>
                    {remoteHostGroups.map((group) => {
                      const isCollapsed = Boolean(collapsedRemoteHosts[group.key]);
                      const busy = hostBatchBusy[group.key] || "";
                      const reconnectableCount = group.disconnectedIds.length + group.revokedIds.length;
                      return (
                        <div
                          key={group.key}
                          className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)]/70 p-3"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <button
                              type="button"
                              onClick={() =>
                                setCollapsedRemoteHosts((prev) => ({
                                  ...prev,
                                  [group.key]: !prev[group.key],
                                }))
                              }
                              className="flex min-w-0 flex-wrap items-center gap-2 text-left"
                            >
                              {isCollapsed ? (
                                <ChevronRight className="h-4 w-4 shrink-0 text-[var(--ink-muted)]" />
                              ) : (
                                <ChevronDown className="h-4 w-4 shrink-0 text-[var(--ink-muted)]" />
                              )}
                              <Server className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />
                              <span className="text-[13px] font-bold text-[var(--ink-primary)]">
                                {group.hostLabel}
                              </span>
                              {group.gatewayAddress && group.gatewayAddress !== group.hostLabel && (
                                <span className="rounded bg-[var(--bg-muted)] px-1.5 py-0.5 font-mono text-[11px] text-[var(--ink-secondary)]">
                                  {group.gatewayAddress}
                                </span>
                              )}
                              <span className="text-[11px] text-[var(--ink-muted)]">
                                共 {group.vaults.length} 个库 · {group.connectedCount} 已连接
                                {group.disconnectedCount > 0 ? ` · ${group.disconnectedCount} 已断开` : ""}
                                {group.revokedCount > 0 ? ` · ${group.revokedCount} 权限收回` : ""}
                              </span>
                            </button>
                            <div className="flex flex-wrap items-center gap-1.5">
                              {reconnectableCount > 0 && (
                                <button
                                  type="button"
                                  disabled={Boolean(busy)}
                                  onClick={() => void handleBatchReconnectHost(group)}
                                  className="inline-flex items-center gap-1 rounded-lg bg-[var(--accent)] px-2.5 py-1 text-[11px] font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                                >
                                  {busy === "reconnect" ? (
                                    <Loader2 className="h-3 w-3 animate-spin" />
                                  ) : (
                                    <Link2 className="h-3 w-3" />
                                  )}
                                  {busy === "reconnect"
                                    ? "重连中..."
                                    : `一键重连全部 (${reconnectableCount})`}
                                </button>
                              )}
                              {group.connectedIds.length > 0 && (
                                <button
                                  type="button"
                                  disabled={Boolean(busy)}
                                  onClick={() => void handleBatchDisconnectHost(group)}
                                  className="inline-flex items-center gap-1 rounded-lg border border-rose-200 bg-rose-50/70 px-2.5 py-1 text-[11px] font-semibold text-rose-700 hover:bg-rose-100 dark:border-rose-800 dark:bg-rose-950/35 dark:text-rose-300 disabled:opacity-50"
                                >
                                  {busy === "disconnect" ? (
                                    <Loader2 className="h-3 w-3 animate-spin" />
                                  ) : (
                                    <Unlink className="h-3 w-3" />
                                  )}
                                  {busy === "disconnect"
                                    ? "断开中..."
                                    : `一键断开全部 (${group.connectedIds.length})`}
                                </button>
                              )}
                            </div>
                          </div>
                          {!isCollapsed && (
                            <div className="mt-3 grid grid-cols-1 gap-3 xl:grid-cols-2">
                              {group.vaults.map(renderVaultCard)}
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}

                {localVaults.length === 0 && remoteHostGroups.length === 0 && (
                  <div className="rounded-xl border border-dashed border-[var(--border-strong)] p-8 text-center text-xs text-[var(--ink-muted)]">
                    暂无已接入的知识库，点击右上角「添加知识库」开始接入。
                  </div>
                )}

              {/* Active Vault Collapsible 2-Level Directory Tree */}
              {activeVault && activeVault.kind === "local" && (
                <div>
                  <div className="mb-2 flex items-center justify-between">
                    <h2 className="flex items-center gap-1.5 text-[13px] font-bold text-[var(--ink-primary)]">
                      <FolderTree className="h-4 w-4 text-[var(--accent)]" />
                      {activeVault.name} 文件夹目录
                    </h2>
                    <span className="text-xs text-[var(--ink-muted)]">
                      点击文件夹可展开子目录或测试搜索
                    </span>
                  </div>
                  {(activeVault.folder_tree || []).length === 0 ? (
                    <div className="rounded-xl border border-dashed border-[var(--border-strong)] p-6 text-center text-xs text-[var(--ink-muted)]">
                      当前知识库下还没有子文件夹
                    </div>
                  ) : (
                    <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                      {(activeVault.folder_tree || []).map((node) => {
                        const dKey = `${activeVault.id}:${node.prefix}`;
                        const hasSub = node.children.length > 0;
                        const isOpen = Boolean(expandedDirs[dKey]);
                        return (
                          <div
                            key={node.prefix}
                            className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-3 text-xs"
                          >
                            <div className="flex items-center justify-between gap-2">
                              {hasSub ? (
                                <button
                                  type="button"
                                  onClick={() =>
                                    setExpandedDirs((prev) => ({ ...prev, [dKey]: !prev[dKey] }))
                                  }
                                  className="flex min-w-0 items-center gap-1.5 text-left font-mono font-semibold text-[var(--ink-primary)]"
                                >
                                  {isOpen ? (
                                    <ChevronDown className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />
                                  ) : (
                                    <ChevronRight className="h-3.5 w-3.5 shrink-0 text-[var(--ink-muted)]" />
                                  )}
                                  <span className="truncate">{node.name}/</span>
                                  {node.mounted && (
                                    <span className="shrink-0 rounded bg-[var(--accent-soft)] px-1.5 py-0.5 font-sans text-[10px] font-semibold text-[var(--accent)]">
                                      挂载
                                    </span>
                                  )}
                                  <span className="rounded bg-[var(--bg-muted)] px-1.5 py-0.5 text-xs text-[var(--ink-muted)]">
                                    {node.children.length}
                                  </span>
                                </button>
                              ) : (
                                <span className="flex min-w-0 items-center gap-1.5 font-mono font-semibold text-[var(--ink-primary)]">
                                  <span className="truncate">{node.name}/</span>
                                  {node.mounted && (
                                    <span className="shrink-0 rounded bg-[var(--accent-soft)] px-1.5 py-0.5 font-sans text-[10px] font-semibold text-[var(--accent)]">
                                      挂载
                                    </span>
                                  )}
                                </span>
                              )}

                              <button
                                type="button"
                                onClick={() => onOpenPlayground(activeVault.id, node.name)}
                                className="shrink-0 font-semibold text-[var(--accent)] hover:underline"
                              >
                                试搜
                              </button>
                            </div>
                            {hasSub && isOpen && (
                              <div className="mt-2 flex flex-wrap gap-1.5 border-t border-[var(--border-subtle)] pt-2">
                                {node.children.map((ch) => (
                                  <button
                                    key={ch.prefix}
                                    type="button"
                                    onClick={() => onOpenPlayground(activeVault.id, ch.name)}
                                    className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-0.5 font-mono text-xs text-[var(--ink-secondary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                                  >
                                    {ch.name}/
                                  </button>
                                ))}
                              </div>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              )}

              {/* Collapsible Domain Profile Panel (AI Auto-Maintained + Manual Override) */}
              {activeVault && activeVault.kind === "local" && (
                <details className="group rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4">
                  <summary className="flex cursor-pointer list-none flex-wrap items-center justify-between gap-2 text-[13px] font-bold text-[var(--ink-primary)] focus-visible:outline-2 focus-visible:outline-[var(--accent)]">
                    <span className="inline-flex items-center gap-2">
                      <Sparkles className="h-4 w-4 text-[var(--accent)]" />
                      <span>领域画像（用于引导 AI 精准提词）</span>
                      <span
                        className={`rounded px-2 py-0.5 text-[11px] font-semibold ${
                          activeVault.domain_profile?.locked || activeVault.domain_profile?.source === "manual"
                            ? "bg-amber-100 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300"
                            : activeVault.domain_profile?.domain
                              ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300"
                              : "bg-[var(--bg-muted)] text-[var(--ink-muted)]"
                        }`}
                      >
                        {activeVault.domain_profile?.locked || activeVault.domain_profile?.source === "manual"
                          ? "已手动锁定"
                          : activeVault.domain_profile?.domain
                            ? "AI 自动维护"
                            : "待生成"}
                      </span>
                    </span>
                    <span className="max-w-full truncate font-normal text-xs text-[var(--ink-muted)]">
                      {activeVault.domain_profile?.domain || "展开查看或手动配置"}
                    </span>
                  </summary>

                  <form
                    method="POST"
                    onSubmit={(e) => {
                      e.preventDefault();
                      void handleDomainProfileAction("save");
                    }}
                    className="mt-4 space-y-3 border-t border-[var(--border-subtle)] pt-3 text-xs"
                  >
                    <div>
                      <label
                        htmlFor={`dp-domain-${activeVault.id}`}
                        className="mb-1 block font-medium text-[var(--ink-secondary)]"
                      >
                        行业与业务范围（≤60字，勿包含机密客户或金额）
                      </label>
                      <input
                        id={`dp-domain-${activeVault.id}`}
                        name="domain"
                        value={profileDomain}
                        onChange={(e) => setProfileDomain(e.target.value)}
                        placeholder="例：轨道交通弓网在线监测、接触网/靴轨检测及软硬件交付项目"
                        className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-2 text-xs text-[var(--ink-primary)] focus-visible:outline-2 focus-visible:outline-[var(--accent)]"
                      />
                    </div>
                    <div>
                      <label
                        htmlFor={`dp-hints-${activeVault.id}`}
                        className="mb-1 block font-medium text-[var(--ink-secondary)]"
                      >
                        核心实体命名格式（用 ； 或换行分隔，3–5 项）
                      </label>
                      <input
                        id={`dp-hints-${activeVault.id}`}
                        name="entity_hints"
                        value={profileHints}
                        onChange={(e) => setProfileHints(e.target.value)}
                        placeholder="例：项目号(JCxx-xx)；合同号(GWYYYYMMxxx)；标准(GB/T、TB/T)；核心器件(CTA120/PAC110)"
                        className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-2 text-xs text-[var(--ink-primary)] focus-visible:outline-2 focus-visible:outline-[var(--accent)]"
                      />
                    </div>
                    <div>
                      <label
                        htmlFor={`dp-tips-${activeVault.id}`}
                        className="mb-1 block font-medium text-[var(--ink-secondary)]"
                      >
                        AI 提词建议
                      </label>
                      <textarea
                        id={`dp-tips-${activeVault.id}`}
                        name="query_tips"
                        rows={2}
                        value={profileTips}
                        onChange={(e) => setProfileTips(e.target.value)}
                        placeholder="例：优先提炼项目号、线路、设备名与指标，剔除「简要说明、最近进展」等泛化问法"
                        className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-2 text-xs text-[var(--ink-primary)] focus-visible:outline-2 focus-visible:outline-[var(--accent)]"
                      />
                    </div>

                    <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <button
                          type="button"
                          disabled={Boolean(profileBusy) || !llmCompiler?.ready}
                          onClick={() => void handleDomainProfileAction("generate")}
                          className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 font-semibold text-[var(--ink-primary)] hover:bg-[var(--bg-muted)] disabled:opacity-50"
                        >
                          {profileBusy === "generate" ? (
                            <Loader2 className="h-3.5 w-3.5 animate-spin" />
                          ) : (
                            <RefreshCw className="h-3.5 w-3.5" />
                          )}
                          AI 重新生成
                        </button>
                        {(activeVault.domain_profile?.locked || activeVault.domain_profile?.source === "manual") && (
                          <button
                            type="button"
                            disabled={Boolean(profileBusy)}
                            onClick={() => void handleDomainProfileAction("unlock")}
                            className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-3 py-1.5 font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] disabled:opacity-50"
                          >
                            恢复 AI 自动维护
                          </button>
                        )}
                      </div>
                      <button
                        type="submit"
                        disabled={Boolean(profileBusy) || !profileDomain.trim()}
                        className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3.5 py-1.5 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                      >
                        {profileBusy === "save" ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <Check className="h-3.5 w-3.5" />
                        )}
                        保存手动画像
                      </button>
                    </div>
                  </form>
                </details>
              )}
            </div>
            );
          })()}

          {/* SUB-TAB 2: ERRATA & VAULT MEMORY */}
          {subTab === "memory" && (
            <div className="space-y-4">
              {/* Vault Memory Toolbar + Deep Link to Standalone Agent Memory */}
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] px-3.5 py-2.5 text-xs">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-semibold text-[var(--ink-primary)]">
                    当前知识库第 4 层记忆与纠错（{activeVault?.name}）
                  </span>
                  {onOpenMemoryPage && (
                    <button
                      type="button"
                      onClick={onOpenMemoryPage}
                      className="font-medium text-[var(--accent)] hover:underline"
                    >
                      前往「Agent 记忆」管理跨项目个人记忆 →
                    </button>
                  )}
                </div>

                <div className="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    disabled={memBusy !== "" || !activeVault?.capabilities.can_edit_memory}
                    onClick={() => void handleMemoryLint()}
                    className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] disabled:opacity-40"
                  >
                    <RefreshCw className={`mr-1 inline h-3.5 w-3.5 ${memBusy === "lint" ? "animate-spin" : ""}`} />
                    体检 (Lint)
                  </button>
                  <button
                    type="button"
                    disabled={memBusy !== "" || !activeVault?.capabilities.can_edit_memory}
                    onClick={() => void handleMemoryDream(true)}
                    className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] disabled:opacity-40"
                  >
                    <Sparkles className="mr-1 inline h-3.5 w-3.5" />
                    AI 整理预览
                  </button>
                  <button
                    type="button"
                    disabled={memBusy !== "" || !activeVault?.capabilities.can_edit_memory}
                    onClick={() => void handleMemoryDream(false)}
                    className="rounded-lg bg-[var(--accent)] px-2.5 py-1.5 font-medium text-white hover:bg-[var(--accent-hover)] disabled:opacity-40"
                  >
                    {memBusy === "dream" ? "整理中..." : "执行 AI 整理"}
                  </button>
                </div>
              </div>

              {memLintReport && (
                <div className="rounded-xl border border-sky-300 bg-sky-50/50 p-3 text-xs text-sky-900 dark:border-sky-800 dark:bg-sky-950/30 dark:text-sky-200">
                  <div className="flex items-center justify-between font-semibold">
                    <span>体检结果：活跃 {memLintReport.active_count} 条 · 缺触发词 {memLintReport.thin_triggers_count} 条 · 疑似重复簇 {memLintReport.duplicate_clusters.length} 组 · 过期归档 {memLintReport.expired_archived.length} 条</span>
                    <button type="button" onClick={() => setMemLintReport(null)} className="opacity-70 hover:opacity-100"><X className="h-3.5 w-3.5" /></button>
                  </div>
                </div>
              )}

              {memDreamReport && (
                <div className="rounded-xl border border-violet-300 bg-violet-50/50 p-3 text-xs text-violet-900 dark:border-violet-800 dark:bg-violet-950/30 dark:text-violet-200">
                  <div className="flex items-center justify-between font-semibold">
                    <span>
                      {memDreamReport.dry_run ? "AI 整理预览" : "AI 整理已完成"}：
                      补充触发词 {memDreamReport.enriched.length} 条 · 合并 {memDreamReport.merged.length} 组 · 发现冲突 {memDreamReport.conflicts.length} 处
                    </span>
                    <button type="button" onClick={() => setMemDreamReport(null)} className="opacity-70 hover:opacity-100"><X className="h-3.5 w-3.5" /></button>
                  </div>
                  {memDreamReport.conflicts.length > 0 && (
                    <ul className="mt-1.5 list-disc pl-4 text-[11px]">
                      {memDreamReport.conflicts.map((c, idx) => (
                        <li key={idx}>{c.summary} ({c.ids.join(", ")})</li>
                      ))}
                    </ul>
                  )}
                </div>
              )}

              {!activeVault?.capabilities.can_edit_memory ? (
                <div className="flex items-center gap-2 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-5 text-xs text-[var(--ink-secondary)]">
                  <Lock className="h-4 w-4 text-[var(--ink-muted)]" />
                  <span>共享知识库为只读模式，请在共享该知识库的电脑上添加或修改补充说明。</span>
                </div>
              ) : (
                <div className="grid grid-cols-1 gap-5 xl:grid-cols-12">
                  {/* Write Memory Card */}
                  <div className="space-y-3 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4 text-xs xl:col-span-5">
                    <div className="font-bold text-[var(--ink-primary)]">新增补充说明 / 纠错</div>
                    <select
                      value={newKind}
                      onChange={(e) => setNewKind(e.target.value)}
                      className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--ink-primary)]"
                    >
                      <option value="auto">✨ AI 自动判断类型（推荐）</option>
                      <option value="errata">纠错提醒（搜索时优先挂在原件上）</option>
                      <option value="decision">重要结论 / 决策</option>
                      <option value="insight">经验与备忘</option>
                      <option value="glossary">专有名词解释</option>
                      <option value="procedure">实操流程 / 避坑指南</option>
                    </select>
                    <textarea
                      rows={4}
                      value={newText}
                      onChange={(e) => setNewText(e.target.value)}
                      placeholder="直接输入补充说明、最新变化或纠错内容…（类型/触发词/标签可交给 AI 自动填写）"
                      className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] p-2.5 text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                    />
                    {(() => {
                      const filledCount =
                        (newTriggers.trim() ? 1 : 0) +
                        (newWhy.trim() ? 1 : 0) +
                        (newSources.trim() ? 1 : 0) +
                        (newTags.trim() ? 1 : 0);
                      return (
                        <div className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)]/70">
                          <button
                            type="button"
                            onClick={() => setShowMemAdvanced((v) => !v)}
                            className="flex w-full items-center justify-between px-2.5 py-1.5 text-[11px] font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                          >
                            <span className="inline-flex items-center gap-1">
                              {showMemAdvanced ? (
                                <ChevronDown className="h-3.5 w-3.5" />
                              ) : (
                                <ChevronRight className="h-3.5 w-3.5" />
                              )}
                              高级字段（可选 · 留空时保存后由 AI 自动补全）
                            </span>
                            {!showMemAdvanced && filledCount > 0 && (
                              <span className="rounded-full bg-[var(--accent-soft)] px-1.5 py-0.5 text-[10px] font-semibold text-[var(--accent)]">
                                已填 {filledCount} 项
                              </span>
                            )}
                          </button>
                          {showMemAdvanced && (
                            <div className="space-y-2 border-t border-[var(--border-default)] p-2.5">
                              <input
                                value={newTriggers}
                                onChange={(e) => setNewTriggers(e.target.value)}
                                placeholder="举一反三触发词（推荐 3-6 个口语别名/场景，逗号隔开）"
                                className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--ink-primary)]"
                              />
                              <input
                                value={newWhy}
                                onChange={(e) => setNewWhy(e.target.value)}
                                placeholder="背景原因 / 纠偏来源（可选）"
                                className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--ink-primary)]"
                              />
                              <input
                                value={newSources}
                                onChange={(e) => setNewSources(e.target.value)}
                                placeholder="关联文档/Wiki路径（可选，多个用逗号隔开）"
                                className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 font-mono text-xs text-[var(--ink-primary)]"
                              />
                              <input
                                value={newTags}
                                onChange={(e) => setNewTags(e.target.value)}
                                placeholder="标签（可选，逗号分隔）"
                                className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--ink-primary)]"
                              />
                            </div>
                          )}
                        </div>
                      );
                    })()}
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        disabled={!newText.trim() || memBusy === "autofill" || memBusy === "save"}
                        onClick={() => void handleAutofillMemory()}
                        title="先预览 AI 自动判断的类型、触发词与标签"
                        className="inline-flex items-center justify-center gap-1.5 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-2 text-xs font-semibold text-[var(--ink-primary)] hover:bg-[var(--bg-muted)] disabled:opacity-40"
                      >
                        <Sparkles className={`h-3.5 w-3.5 text-[var(--accent)] ${memBusy === "autofill" ? "animate-pulse" : ""}`} />
                        {memBusy === "autofill" ? "AI 填写中..." : "AI 帮填"}
                      </button>
                      <button
                        type="button"
                        disabled={!newText.trim() || memBusy === "save" || memBusy === "autofill"}
                        onClick={() => void handleCreateMemory()}
                        className="inline-flex flex-1 items-center justify-center gap-1.5 rounded-lg bg-[var(--accent)] py-2 text-xs font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-40"
                      >
                        <Plus className="h-3.5 w-3.5" />
                        {memBusy === "save" ? "保存中..." : "保存补充"}
                      </button>
                    </div>
                  </div>

                  {/* Memory List */}
                  <div className="space-y-3 xl:col-span-7">
                    <div className="flex flex-wrap items-center gap-2 text-xs">
                      <select
                        value={memStatusFilter}
                        onChange={(e) => setMemStatusFilter(e.target.value)}
                        className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
                      >
                        <option value="active">生效中</option>
                        <option value="superseded">已被替代</option>
                        <option value="consolidated">已沉淀</option>
                        <option value="archived">已归档</option>
                        <option value="all">全部状态</option>
                      </select>
                      <select
                        value={memKindFilter}
                        onChange={(e) => setMemKindFilter(e.target.value)}
                        className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
                      >
                        <option value="all">全部类型</option>
                        <option value="errata">纠错提醒</option>
                        <option value="decision">结论决策</option>
                        <option value="insight">经验备忘</option>
                        <option value="glossary">名词解释</option>
                        <option value="procedure">实操流程</option>
                      </select>
                      <select
                        value={memSortBy}
                        onChange={(e) => setMemSortBy(e.target.value as typeof memSortBy)}
                        aria-label="记忆时间排序"
                        className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
                      >
                        <option value="updated_desc">最近更新（新→旧）</option>
                        <option value="updated_asc">最早更新（旧→新）</option>
                        <option value="created_desc">最近创建（新→旧）</option>
                        <option value="created_asc">最早创建（旧→新）</option>
                        <option value="default">默认（置顶优先）</option>
                      </select>
                      <input
                        value={memQ}
                        onChange={(e) => setMemQ(e.target.value)}
                        onKeyDown={(e) => e.key === "Enter" && void loadMemory()}
                        placeholder="按正文/触发词筛选..."
                        className="min-w-[140px] flex-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
                      />
                    </div>

                    {memItems.length === 0 ? (
                      <div className="rounded-xl border border-dashed border-[var(--border-strong)] p-8 text-center text-xs text-[var(--ink-muted)]">
                        当前筛选条件下暂无补充记录
                      </div>
                    ) : (
                      <div className="space-y-2.5">
                        {memItems.map((m) => (
                          <div
                            key={m.note_id}
                            title={m.note_id}
                            className={`rounded-xl border p-3.5 text-xs ${
                              m.kind === "errata"
                                ? "border-amber-300 bg-amber-50/50 dark:border-amber-700 dark:bg-amber-950/30"
                                : "border-[var(--border-default)] bg-[var(--bg-surface)]"
                            }`}
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <div className="flex flex-wrap items-center gap-1.5">
                                <span
                                  className={`rounded px-2 py-0.5 text-xs font-semibold ${
                                    m.kind === "errata"
                                      ? "bg-amber-100 text-amber-900 dark:bg-amber-900/60 dark:text-amber-200"
                                      : "bg-[var(--accent-soft)] text-[var(--accent)]"
                                  }`}
                                >
                                  {MEMORY_KIND_LABELS[m.kind] || m.kind}
                                </span>
                                {m.status !== "active" && (
                                  <span className="rounded bg-slate-200 px-1.5 py-0.5 text-[11px] text-slate-700 dark:bg-slate-800 dark:text-slate-300">
                                    {MEMORY_STATUS_LABELS[m.status] || m.status}
                                  </span>
                                )}
                                {enrichingMemIds.includes(m.note_id) && (
                                  <span className="inline-flex animate-pulse items-center gap-1 rounded bg-violet-100 px-1.5 py-0.5 text-[11px] font-medium text-violet-700 dark:bg-violet-950/60 dark:text-violet-300">
                                    <Sparkles className="h-3 w-3" />
                                    AI 补全中…
                                  </span>
                                )}
                                <span
                                  title={`创建：${formatShanghaiDateTime(m.created_at)}\n更新：${formatShanghaiDateTime(m.updated_at || m.created_at)}（上海时间）`}
                                  className="font-mono text-xs text-[var(--ink-muted)]"
                                >
                                  {memSortBy === "created_desc" || memSortBy === "created_asc"
                                    ? `创建 ${formatShanghaiDateTime(m.created_at)}`
                                    : formatShanghaiDateTime(m.updated_at || m.created_at)}
                                </span>
                              </div>
                              <div className="flex items-center gap-1">
                                <button
                                  type="button"
                                  onClick={() =>
                                    void api
                                      .updateMemory({
                                        vault_id: activeVault.id,
                                        note_id: m.note_id,
                                        status: m.status === "archived" ? "active" : "archived",
                                      })
                                      .then(() => loadMemory())
                                  }
                                  className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-0.5 text-xs text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                                >
                                  <Archive className="mr-1 inline h-3 w-3" />
                                  {m.status === "archived" ? "恢复" : "归档"}
                                </button>
                                <button
                                  type="button"
                                  onClick={() =>
                                    void api.deleteMemory(activeVault.id, m.note_id).then(() => {
                                      void loadMemory();
                                      onRefresh();
                                    })
                                  }
                                  className="rounded p-1 text-[var(--ink-muted)] hover:bg-rose-50 hover:text-rose-600 dark:hover:bg-rose-950/50 dark:hover:text-rose-400"
                                >
                                  <Trash2 className="h-3.5 w-3.5" />
                                </button>
                              </div>
                            </div>
                            <p className="mt-2 text-[13px] leading-relaxed text-[var(--ink-primary)]">
                              {m.text}
                            </p>
                            {m.why && (
                              <div className="mt-1 text-[11px] text-[var(--ink-muted)]">
                                原因：{m.why}
                              </div>
                            )}
                            {((m.triggers || []).length > 0 || (m.tags || []).length > 0) && (
                              <div className="mt-2 flex flex-wrap gap-1">
                                {(m.triggers || []).map((t) => (
                                  <span
                                    key={`trig-${t}`}
                                    className="rounded-full bg-[var(--bg-muted)] px-2 py-0.5 text-[11px] text-[var(--ink-secondary)]"
                                  >
                                    #{t}
                                  </span>
                                ))}
                                {(m.tags || []).map((tg) => (
                                  <span
                                    key={`tag-${tg}`}
                                    className="rounded-full border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2 py-0.5 text-[11px] text-[var(--ink-muted)]"
                                  >
                                    tag:{tg}
                                  </span>
                                ))}
                              </div>
                            )}
                            {(m.related_sources || []).length > 0 && (
                              <div className="mt-2 flex flex-wrap gap-1.5">
                                {(m.related_sources || []).map((s) => (
                                  <span
                                    key={s}
                                    className="rounded border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2 py-0.5 font-mono text-xs text-[var(--ink-secondary)]"
                                  >
                                    {s}
                                  </span>
                                ))}
                              </div>
                            )}
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              )}
            </div>
          )}

          {/* SUB-TAB 3: SYNONYMS DICTIONARY */}
          {subTab === "synonyms" && (
            <div className="space-y-4">
              {!activeVault?.capabilities.can_edit_synonyms ? (
                <div className="flex items-center gap-2 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-5 text-xs text-[var(--ink-secondary)]">
                  <Lock className="h-4 w-4 text-[var(--ink-muted)]" />
                  <span>共享知识库不支持直接修改同义词表。</span>
                </div>
              ) : (
                <div className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <div className="text-[13px] font-bold text-[var(--ink-primary)]">
                        同义词表（{activeVault.name}）
                      </div>
                      <p className="text-xs text-[var(--ink-muted)]">
                        把常见简称、俗称或英文缩写对应到文档里的正式说法，保存后立即生效。
                      </p>
                    </div>
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        onClick={() =>
                          setSynGroups([...synGroups, { canonical: "", aliases: "" }])
                        }
                        className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs font-semibold text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                      >
                        <Plus className="h-3.5 w-3.5" /> 添加一组
                      </button>
                      <button
                        type="button"
                        onClick={() => void saveSynonyms()}
                        className="inline-flex items-center gap-1 rounded-lg bg-[var(--accent)] px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-[var(--accent-hover)]"
                      >
                        <Check className="h-3.5 w-3.5" /> 保存
                      </button>
                    </div>
                  </div>

                  {synLoading ? (
                    <div className="py-10 text-center text-xs text-[var(--ink-muted)]">
                      正在加载同义词表...
                    </div>
                  ) : synGroups.length === 0 ? (
                    <div className="mt-4 rounded-xl border border-dashed border-[var(--border-strong)] bg-[var(--bg-surface)] p-6 text-center text-xs text-[var(--ink-muted)]">
                      暂无同义词，点击右上「添加一组」可把常用简称或缩写关联到正式名词。
                    </div>
                  ) : (
                    <div className="mt-4 space-y-2.5">
                      {synGroups.map((g, idx) => (
                        <div
                          key={idx}
                          className="grid grid-cols-1 gap-2 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] p-3 sm:grid-cols-11"
                        >
                          <div className="sm:col-span-5">
                            <label className="mb-1 block text-xs font-medium text-[var(--ink-muted)]">
                              文档中的正式说法（逗号分隔）
                            </label>
                            <input
                              value={g.canonical}
                              onChange={(e) => {
                                const nxt = [...synGroups];
                                nxt[idx] = { ...nxt[idx], canonical: e.target.value };
                                setSynGroups(nxt);
                              }}
                              placeholder="如 受电弓滑板"
                              className="w-full rounded-md border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
                            />
                          </div>
                          <div className="sm:col-span-5">
                            <label className="mb-1 block text-xs font-medium text-[var(--ink-muted)]">
                              常见简称 / 别名 / 英文缩写
                            </label>
                            <input
                              value={g.aliases}
                              onChange={(e) => {
                                const nxt = [...synGroups];
                                nxt[idx] = { ...nxt[idx], aliases: e.target.value };
                                setSynGroups(nxt);
                              }}
                              placeholder="如 滑板条, Panto Slider"
                              className="w-full rounded-md border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
                            />
                          </div>
                          <div className="flex items-end justify-end sm:col-span-1">
                            <button
                              type="button"
                              onClick={() =>
                                setSynGroups(synGroups.filter((_, i) => i !== idx))
                              }
                              className="rounded p-1.5 text-[var(--ink-muted)] hover:bg-rose-50 hover:text-rose-600 dark:hover:bg-rose-950/50 dark:hover:text-rose-400"
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      </main>

      {/* Right Inspector (368px) — Selected Vault Overview & Maintenance */}
      <aside className="flex w-full shrink-0 flex-col border-t border-[var(--border-default)] bg-[var(--bg-sidebar)] lg:w-[368px] lg:border-t-0 lg:border-l">
        <div className="space-y-2 border-b border-[var(--border-default)] px-4 py-3">
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs font-semibold text-[var(--ink-muted)]">当前知识库</span>
            {activeVault && (
              <span className="rounded-md bg-[var(--bg-surface)] px-1.5 py-0.5 font-mono text-[10.5px] font-medium text-[var(--ink-secondary)] ring-1 ring-[var(--border-subtle)]">
                近 24h 查询 {activeVaultCalls} 次
              </span>
            )}
          </div>
          <div className="flex items-center gap-2">
            <BrandGlyph
              brand={activeVault?.kind === "remote" ? "tailscale" : "obsidian"}
              className="h-4 w-4 shrink-0"
            />
            <div className="min-w-0 flex-1 truncate text-[14px] font-bold text-[var(--ink-primary)]">
              {activeVault ? activeVault.name : "未选择知识库"}
            </div>
          </div>
          {activeVault && (
            <>
              <div className="flex flex-wrap items-center gap-1.5">
                <span
                  className={`inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[11px] font-semibold ${
                    isActiveSyncing
                      ? "bg-cyan-500/15 text-cyan-700 ring-1 ring-cyan-400/50 dark:bg-cyan-500/20 dark:text-cyan-300 dark:ring-cyan-500/40"
                      : activeVault.kind === "remote"
                        ? activeVault.disconnected
                          ? "bg-slate-200 text-slate-600 dark:bg-slate-800 dark:text-slate-400"
                          : activeVault.access_revoked
                            ? "bg-amber-100 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300"
                            : activeVault.ready
                              ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300"
                              : "bg-rose-50 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300"
                        : activeVault.source_available === false
                          ? "bg-rose-50 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300"
                          : activeVault.ready
                            ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300"
                            : "bg-amber-50 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300"
                  }`}
                >
                  {isActiveSyncing && <Loader2 className="h-3 w-3 animate-spin" />}
                  {isActiveSyncing
                    ? formatSyncProgressLabel(activeSyncJob)
                    : activeVault.kind === "remote"
                      ? activeVault.disconnected
                        ? "共享 · 已断开"
                        : activeVault.access_revoked
                          ? "共享 · 权限已收回"
                          : activeVault.ready
                            ? "共享 · 已连接"
                            : "共享 · 连接异常"
                      : activeVault.source_available === false
                        ? "源目录离线"
                        : activeVault.ready
                          ? "就绪"
                          : "正在建立索引"}
                </span>
                {activeVault.kind === "local" && (() => {
                  const dtConn = dingtalkConnectedMap.get(activeVault.id);
                  const effSensitive = dtConn?.sensitive ?? activeVault.sensitive;
                  const effEgress = dtConn?.llm_egress ?? activeVault.llm_egress;
                  return (
                    <>
                      <span
                        className={`rounded-md px-1.5 py-0.5 text-[11px] font-medium ${
                          activeVault.source_type === "ima"
                            ? "bg-sky-500/15 text-sky-700 dark:text-sky-300"
                            : activeVault.source_type === "nas"
                              ? "bg-slate-500/15 text-slate-700 dark:bg-slate-500/25 dark:text-slate-200"
                              : activeVault.source_type === "svn"
                                ? "bg-amber-500/15 text-amber-800 dark:text-amber-300"
                                : activeVault.source_type === "feishu"
                                  ? "bg-indigo-500/15 text-indigo-700 dark:bg-indigo-500/25 dark:text-indigo-300"
                                  : isDingTalkSourceType(activeVault.source_type)
                                    ? "bg-cyan-500/15 text-cyan-700 dark:text-cyan-300"
                                    : activeVault.storage_mode === "managed"
                                      ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                                      : "bg-[var(--bg-muted)] text-[var(--ink-secondary)]"
                        }`}
                      >
                        {activeVault.source_type === "ima"
                          ? "腾讯 ima 只读同步"
                          : activeVault.source_type === "nas"
                            ? "NAS 只读同步"
                            : activeVault.source_type === "svn"
                              ? `SVN 只读同步${activeVault.svn_revision ? ` (r${activeVault.svn_revision})` : ""}`
                              : activeVault.source_type === "feishu"
                                ? "飞书只读同步"
                                : isDingTalkSourceType(activeVault.source_type)
                                  ? getDingTalkSyncLabel(activeVault.source_type, effSensitive, effEgress)
                                  : activeVault.storage_mode === "managed"
                                    ? "原目录只读"
                                    : "原地自包含"}
                      </span>
                      {activeVault.source_type === "ima" && (
                        <button
                          type="button"
                          onClick={() => setImaModalOpen(true)}
                          className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--ink-secondary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                        >
                          管理同步
                        </button>
                      )}
                      {activeVault.source_type === "nas" && (
                        <button
                          type="button"
                          onClick={() => {
                            setNasInitialConnId(activeVault.nas_connection_id || "");
                            setNasModalOpen(true);
                          }}
                          className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--ink-secondary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                        >
                          管理同步
                        </button>
                      )}
                      {activeVault.source_type === "svn" && (
                        <button
                          type="button"
                          onClick={() => {
                            setSvnInitialConnId(activeVault.svn_connection_id || "");
                            setSvnModalOpen(true);
                          }}
                          className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--ink-secondary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                        >
                          管理同步
                        </button>
                      )}
                      {activeVault.source_type === "feishu" && (
                        <button
                          type="button"
                          onClick={() => {
                            setFeishuInitialConnId(activeVault.feishu_connection_id || "");
                            setFeishuModalOpen(true);
                          }}
                          className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--ink-secondary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                        >
                          管理同步
                        </button>
                      )}
                    </>
                  );
                })()}
                {isDingTalkSourceType(activeVault.source_type) && (() => {
                  const dtConn = dingtalkConnectedMap.get(activeVault.id);
                  const badges = getDingTalkVaultStatusBadges(dtConn);
                  const curMode = resolvePrivacyMode(
                    dtConn?.sensitive ?? activeVault.sensitive,
                    dtConn?.llm_egress ?? activeVault.llm_egress,
                  );
                  const privacyBusy = savingPrivacyVaultId === activeVault.id;
                  return (
                    <>
                      {((activeVault.dingtalk_stub_count ?? 0) > 0 || (activeVault.dingtalk_pending_count ?? 0) > 0) && (
                        <span className="rounded-md bg-amber-500/15 px-1.5 py-0.5 text-[11px] font-medium text-amber-700 dark:text-amber-300">
                          {(activeVault.dingtalk_stub_count ?? 0) > 0 ? `占位 ${activeVault.dingtalk_stub_count}` : ""}
                          {(activeVault.dingtalk_stub_count ?? 0) > 0 && (activeVault.dingtalk_pending_count ?? 0) > 0 ? " · " : ""}
                          {(activeVault.dingtalk_pending_count ?? 0) > 0 ? `待转写 ${activeVault.dingtalk_pending_count}` : ""}
                        </span>
                      )}
                      {badges.map((b) => (
                        <span
                          key={b.key}
                          className={`rounded-md px-1.5 py-0.5 text-[11px] font-medium ${
                            b.tone === "rose"
                              ? "bg-rose-100 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300"
                              : b.tone === "amber"
                                ? "bg-amber-100 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300"
                                : b.tone === "cyan"
                                  ? "bg-cyan-100 text-cyan-800 dark:bg-cyan-950/60 dark:text-cyan-300"
                                  : "bg-slate-100 text-slate-700 dark:bg-slate-800 dark:text-slate-300"
                          }`}
                        >
                          {b.label}
                        </span>
                      ))}
                      <button
                        type="button"
                        onClick={() => {
                          setDingtalkInitialTab(getDingTalkTabForSourceType(activeVault.source_type));
                          setDingtalkModalOpen(true);
                        }}
                        className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--ink-secondary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                      >
                        管理同步
                      </button>
                      <div className="flex w-full flex-wrap items-center gap-1.5 pt-0.5 text-[11px]">
                        <span className="inline-flex items-center gap-1 text-[var(--ink-muted)]">
                          <Lock className="h-3 w-3" /> 隐私限制
                        </span>
                        <div className="inline-flex overflow-hidden rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)]">
                          {DINGTALK_PRIVACY_MODES.map((opt) => {
                            const active = curMode === opt.id;
                            return (
                              <button
                                key={opt.id}
                                type="button"
                                disabled={privacyBusy}
                                title={opt.label}
                                onClick={() => {
                                  if (!active) {
                                    void handleSetDingTalkPrivacy(activeVault.id, opt.id);
                                  }
                                }}
                                className={`px-2 py-0.5 text-[10.5px] font-medium transition-colors disabled:opacity-50 ${
                                  active
                                    ? opt.id === "forbid"
                                      ? "bg-rose-600 text-white"
                                      : opt.id === "only_local"
                                        ? "bg-amber-500 text-white"
                                        : "bg-[var(--bg-muted)] text-[var(--ink-primary)]"
                                    : "text-[var(--ink-muted)] hover:bg-[var(--bg-subtle)] hover:text-[var(--ink-primary)]"
                                }`}
                              >
                                {opt.shortLabel}
                              </button>
                            );
                          })}
                        </div>
                        {privacyBusy && <Loader2 className="h-3 w-3 animate-spin text-[var(--ink-muted)]" />}
                      </div>
                    </>
                  );
                })()}
              </div>
              <div className="flex items-center gap-1.5 font-mono text-[11px] text-[var(--ink-muted)]">
                <span className="min-w-0 flex-1 truncate" title={activeVault.kind === "remote" ? activeVault.gateway_url || activeVault.mcp_url : activeVault.sources_path || activeVault.path}>
                  {activeVault.kind === "remote"
                    ? activeVault.gateway_url || activeVault.mcp_url
                    : activeVault.sources_path || activeVault.path}
                </span>
                {activeVault.kind === "local" && (activeVault.sources_path || activeVault.path) && (
                  <button
                    type="button"
                    onClick={() =>
                      void handleOpenOrCopyPath(
                        activeVault.sources_path || activeVault.path,
                        "原始目录路径",
                      )
                    }
                    className="inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 font-sans text-[11px] font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] hover:text-[var(--accent)]"
                    title={isTauriRuntime() ? "在访达/资源管理器中打开" : "复制路径"}
                  >
                    {isTauriRuntime() ? (
                      <ExternalLink className="h-3 w-3" />
                    ) : (
                      <Copy className="h-3 w-3" />
                    )}
                    {isTauriRuntime() ? "打开" : "复制"}
                  </button>
                )}
              </div>
              {activeVault.kind === "local" &&
                activeVault.storage_mode === "managed" &&
                activeVault.source_available === false && (
                  <button
                    type="button"
                    onClick={() => void chooseFolder("relink")}
                    className="inline-flex shrink-0 items-center gap-1 rounded bg-amber-100 px-2 py-0.5 font-sans text-[11px] font-semibold text-amber-900 hover:bg-amber-200 dark:bg-amber-950/70 dark:text-amber-200"
                  >
                    <Link2 className="h-3 w-3" /> 重定位源目录
                  </button>
                )}
            </>
          )}
        </div>

        <div className="flex-1 space-y-4 overflow-y-auto p-4 text-xs">
          {activeVault ? (
            <>
              {/* Single-Vault Compact Overview Card */}
              <section className="overflow-hidden rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-primary)]">
                <div className="flex flex-wrap items-center justify-between gap-1.5 border-b border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-3 py-2 text-[11px]">
                  <div className="flex items-center gap-1.5">
                    <span className="h-1.5 w-1.5 rounded-full bg-[var(--chart-http)]" />
                    <span className="font-semibold text-[var(--ink-primary)]">单库统计</span>
                    {(activeVault.source_bytes ?? 0) > 0 && (
                      <span
                        title={`原始资料 ${formatBytes(activeVault.source_bytes)}${(activeVault.workspace_bytes ?? 0) > 0 ? ` · 镜像与索引占用 ${formatBytes(activeVault.workspace_bytes)}` : ""}`}
                        className="rounded border border-[var(--border-default)] bg-[var(--bg-surface)] px-1.5 py-px font-mono text-[10.5px] text-[var(--ink-secondary)]"
                      >
                        {formatBytes(activeVault.source_bytes)}
                      </span>
                    )}
                  </div>
                  {activeVault.kind === "local" && activeUnsyncedCount > 0 && !isActiveSyncing ? (
                    <span
                      title={activeUnsyncedTooltip}
                      className="rounded bg-amber-100 px-1.5 py-px text-[10.5px] font-semibold text-amber-900 dark:bg-amber-950/60 dark:text-amber-300"
                    >
                      待同步 {activeUnsyncedCount}
                    </span>
                  ) : (
                    activeVault.kind === "local" &&
                    activePendingCount > 0 &&
                    !activeCompileJob &&
                    !isActiveSyncing && (
                      <span className="rounded bg-amber-100 px-1.5 py-px text-[10.5px] font-semibold text-amber-900 dark:bg-amber-950/60 dark:text-amber-300">
                        {activePendingCount} 篇待整理
                      </span>
                    )
                  )}
                </div>

                {/* Live Sync Progress Banner */}
                {isActiveSyncing && activeSyncJob && (() => {
                  const aDone = Math.max(0, activeSyncJob.progress?.done ?? 0);
                  const aTotal = Math.max(0, activeSyncJob.progress?.total ?? 0);
                  const aPct = aTotal > 0 ? Math.min(100, Math.round((aDone / Math.max(1, aTotal)) * 100)) : 0;
                  const aElapsed = formatElapsedDuration(activeSyncJob.started_at, syncNowMs);
                  const aRightBase =
                    aTotal > 0
                      ? `${aDone} / ${aTotal} (${aPct}%)`
                      : aDone > 0
                        ? `已发现 ${aDone} 项`
                        : "后台处理中...";
                  return (
                    <div className="border-b border-cyan-300/60 bg-cyan-50/85 px-3 py-2 text-[11px] dark:border-cyan-700/50 dark:bg-cyan-950/40">
                      <div className="flex flex-wrap items-center justify-between gap-1.5">
                        <span className="flex min-w-0 items-center gap-1.5 font-semibold text-cyan-800 dark:text-cyan-200">
                          <Loader2 className="h-3 w-3 shrink-0 animate-spin text-cyan-600 dark:text-cyan-400" />
                          <span className="shrink-0">{formatSyncPhase(activeSyncJob.progress?.phase)}</span>
                        </span>
                        <span className="shrink-0 whitespace-nowrap font-mono font-semibold text-cyan-800 dark:text-cyan-200">
                          {aRightBase}
                          {aElapsed ? ` · 已用 ${aElapsed}` : ""}
                        </span>
                      </div>
                      {activeSyncJob.progress?.current && (
                        <div className="mt-0.5 truncate text-[10.5px] text-cyan-700 dark:text-cyan-300">
                          {activeSyncJob.progress.current}
                        </div>
                      )}
                      <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-cyan-200/70 dark:bg-cyan-900/60">
                        {aTotal > 0 ? (
                          <div
                            className="h-full rounded-full bg-cyan-500 transition-all duration-300"
                            style={{ width: `${Math.min(100, Math.max(4, aPct))}%` }}
                          />
                        ) : (
                          <div className="h-full w-2/5 animate-pulse rounded-full bg-cyan-500" />
                        )}
                      </div>
                    </div>
                  );
                })()}

                {/* Live AI Compiler Progress Banner */}
                {activeCompileJob && activeCompileJob.status === "running" && (
                  <div className="border-b border-[var(--border-subtle)] bg-[var(--accent-soft)]/70 px-3 py-2 text-[11px]">
                    <div className="flex flex-wrap items-center justify-between gap-1.5">
                      <span className="flex min-w-0 items-center gap-1.5 font-semibold text-[var(--accent)]">
                        <Loader2 className="h-3 w-3 shrink-0 animate-spin" />
                        <span className="truncate">{formatCompilePhase(activeCompileJob.progress?.phase)}</span>
                      </span>
                      <button
                        type="button"
                        disabled={
                          cancellingJobId === activeCompileJob.job_id ||
                          activeCompileJob.progress?.phase === "cancelling"
                        }
                        onClick={() => void handleCancelCompile(activeCompileJob.job_id)}
                        className="inline-flex shrink-0 items-center gap-1 rounded border border-[var(--border-strong)] bg-[var(--bg-surface)] px-1.5 py-0.5 text-[10.5px] font-medium text-[var(--ink-secondary)] hover:border-rose-400 hover:text-rose-600 disabled:opacity-50 dark:hover:text-rose-400"
                      >
                        <Square className="h-2.5 w-2.5 fill-current" />
                        {activeCompileJob.progress?.phase === "cancelling" ? "正在停止" : "停止"}
                      </button>
                    </div>
                    <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 font-mono text-[10.5px] font-semibold text-[var(--ink-secondary)]">
                      <span>
                        {activeCompileJob.progress?.done ?? 0} /{" "}
                        {Math.max(1, activeCompileJob.progress?.total ?? 1)}
                      </span>
                      {(activeCompileJob.progress?.failed_count ?? 0) > 0 && (
                        <span className="font-sans font-normal text-rose-600 dark:text-rose-400">
                          失败 {activeCompileJob.progress?.failed_count}
                        </span>
                      )}
                      {(activeCompileJob.progress?.batch_limit ?? 0) > 0 &&
                        (activeCompileJob.progress?.pending_total ?? activePendingCount) >
                          (activeCompileJob.progress?.total ?? 0) && (
                          <span className="font-sans font-normal text-[var(--ink-muted)]">
                            本批上限 {activeCompileJob.progress?.batch_limit} · 共{" "}
                            {activeCompileJob.progress?.pending_total ?? activePendingCount} 篇
                          </span>
                        )}
                      {(activeCompileJob.progress?.batch_limit ?? 0) === 0 &&
                        (activeCompileJob.progress?.pending_total ?? 0) >
                          (activeCompileJob.progress?.total ?? 0) && (
                          <span className="font-sans font-normal text-[var(--ink-muted)]">
                            归并覆盖 {activeCompileJob.progress?.pending_total} 篇
                          </span>
                        )}
                    </div>
                    {activeCompileJob.progress?.current && (
                      <div className="mt-0.5 truncate text-[10.5px] text-[var(--ink-muted)]">
                        {activeCompileJob.progress.current}
                      </div>
                    )}
                    <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-[var(--bg-muted)]">
                      <div
                        className="h-full rounded-full bg-[var(--accent)] transition-all duration-300"
                        style={{
                          width: `${Math.min(
                            100,
                            Math.max(
                              8,
                              Math.round(
                                ((activeCompileJob.progress?.done ?? 0) /
                                  Math.max(1, activeCompileJob.progress?.total ?? 1)) *
                                  100,
                              ),
                            ),
                          )}%`,
                        }}
                      />
                    </div>
                  </div>
                )}

                <div className="grid grid-cols-2 divide-x divide-y divide-[var(--border-subtle)]">
                  <div className="p-3">
                    <div className="text-[11px] text-[var(--ink-muted)]">原始文档</div>
                    <div className="mt-0.5 font-disp text-xl font-extrabold text-[var(--ink-primary)]">
                      {activeVault.docs}
                    </div>
                    <div className="mt-0.5 truncate text-[11px] text-[var(--ink-muted)]">
                      {activeVault.sources_dir || "原文档"} 文件夹
                    </div>
                  </div>

                  <div className="p-3">
                    <div className="text-[11px] text-[var(--ink-muted)]">AI 整理摘要</div>
                    <div className="mt-0.5 font-disp text-xl font-extrabold text-[var(--ink-primary)]">
                      {activeVault.wiki_docs}
                    </div>
                    <div
                      title={
                        activeSummaryStatus?.tone === "amber"
                          ? activeUnsyncedTooltip
                          : activeVault.wiki_docs < activeVault.docs && activePendingCount === 0
                            ? "同目录下多篇文档会自动归并为综述摘要，并跳过图片、重复副本与无正文存根"
                            : undefined
                      }
                      className={`mt-0.5 truncate text-[11px] ${
                        activeSummaryStatus?.tone === "amber"
                          ? "font-medium text-amber-700 dark:text-amber-400"
                          : "text-[var(--ink-muted)]"
                      }`}
                    >
                      {activeSummaryStatus?.text || "已全部同步"}
                    </div>
                  </div>

                  <div className="p-3">
                    <div className="text-[11px] text-[var(--ink-muted)]">人工补充</div>
                    <div className="mt-0.5 font-disp text-xl font-extrabold text-[var(--ink-primary)]">
                      {activeVault.active_memory_notes}
                    </div>
                    <div className="mt-0.5 text-[11px] text-[var(--ink-muted)]">纠错与经验备注</div>
                  </div>

                  <div className="p-3">
                    <div className="text-[11px] text-[var(--ink-muted)]">可检索段落</div>
                    <div className="mt-0.5 font-disp text-xl font-extrabold text-[var(--chart-http)]">
                      {activeVault.sections}
                    </div>
                    <div className="mt-0.5 text-[11px] text-[var(--ink-muted)]">已建索引</div>
                  </div>
                </div>

                {/* Collapsible IMA stub-only items list */}
                {activeVault.source_type === "ima" && (() => {
                  const stubCount = activeVault.ima_stub_count ?? 0;
                  const stubItems = activeVault.ima_stub_items ?? [];
                  if (stubCount <= 0) return null;
                  return (
                    <div className="border-t border-[var(--border-subtle)] bg-amber-50/60 px-3 py-2 text-[11px] dark:bg-amber-950/25">
                      <button
                        type="button"
                        onClick={() => setImaStubsExpanded((v) => !v)}
                        className="flex w-full items-center justify-between gap-2 text-left font-semibold text-amber-900 dark:text-amber-200"
                      >
                        <span className="inline-flex min-w-0 items-center gap-1.5">
                          <ShieldAlert className="h-3.5 w-3.5 shrink-0 text-amber-600 dark:text-amber-400" />
                          <span className="truncate">
                            {stubCount} 篇 ima 存根无法导出全文
                          </span>
                        </span>
                        <span className="inline-flex shrink-0 items-center gap-0.5 text-[10.5px] font-medium text-amber-700 dark:text-amber-300">
                          {imaStubsExpanded ? "收起" : "明细"}
                          {imaStubsExpanded ? (
                            <ChevronDown className="h-3 w-3" />
                          ) : (
                            <ChevronRight className="h-3 w-3" />
                          )}
                        </span>
                      </button>
                      {imaStubsExpanded && (
                        <div className="mt-2 max-h-40 space-y-1 overflow-y-auto rounded-lg border border-amber-200/80 bg-[var(--bg-surface)] p-2 dark:border-amber-800/60">
                          {stubItems.map((stItem) => (
                            <div
                              key={stItem.media_id}
                              className="flex items-center justify-between gap-2 rounded px-1.5 py-1 text-[10.5px] hover:bg-[var(--bg-subtle)]"
                            >
                              <span className="truncate font-medium text-[var(--ink-primary)]">
                                {stItem.title || stItem.media_id}
                              </span>
                              <span className="shrink-0 truncate font-mono text-[10px] text-[var(--ink-muted)]">
                                {stItem.rel_path || stItem.media_id}
                              </span>
                            </div>
                          ))}
                          {stubCount > stubItems.length && (
                            <div className="px-1.5 pt-1 text-[10px] text-[var(--ink-muted)]">
                              仅展示前 {stubItems.length} 条（共 {stubCount} 条存根）
                            </div>
                          )}
                        </div>
                      )}
                    </div>
                  );
                })()}
              </section>
              {/* Primary Compile Action + Pending File Queue Preview */}
              {activeVault.capabilities.can_sync && (
                <div className="space-y-2">
                  <div className="flex items-center justify-between">
                    <span className="font-bold text-[var(--ink-secondary)]">文档整理与索引</span>
                    <button
                      type="button"
                      onClick={onOpenAgentConfig}
                      className="font-mono text-xs text-[var(--accent)] hover:underline"
                    >
                      {llmCompiler?.ready ? `模型：${llmCompiler.model}` : "配置整理模型"}
                    </button>
                  </div>

                  {(isActiveSyncing || activeUnsyncedCount > 0) && (
                    <button
                      type="button"
                      disabled={isActiveSyncing}
                      title={isActiveSyncing ? formatSyncPhase(activeSyncJob?.progress?.phase) : activeUnsyncedTooltip}
                      onClick={() => void handleAsyncSync(activeVault.id, false)}
                      className={`inline-flex w-full items-center justify-center gap-1.5 rounded-lg border py-2 font-semibold shadow-xs disabled:opacity-75 ${
                        isActiveSyncing
                          ? "border-cyan-400/70 bg-cyan-500/15 text-cyan-800 dark:border-cyan-500/60 dark:text-cyan-200"
                          : "border-amber-400 bg-amber-500 text-white hover:bg-amber-600 dark:border-amber-500 dark:bg-amber-600 dark:hover:bg-amber-500"
                      }`}
                    >
                      <RefreshCw
                        className={`h-3.5 w-3.5 ${isActiveSyncing ? "animate-spin" : ""}`}
                      />
                      {isActiveSyncing
                        ? `正在同步...`
                        : `同步 ${activeUnsyncedCount} 项未同步变更`}
                    </button>
                  )}

                  <button
                    type="button"
                    disabled={activeCompileJob?.status === "running" || startingCompileVid === activeVault.id}
                    onClick={() => void handleStartCompile(activeVault.id)}
                    className="inline-flex w-full items-center justify-center gap-1.5 rounded-lg bg-[var(--accent)] py-2 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                  >
                    {activeCompileJob?.status === "running" || startingCompileVid === activeVault.id ? (
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    ) : (
                      <Sparkles className="h-3.5 w-3.5" />
                    )}
                    {activeCompileJob?.status === "running"
                      ? "正在整理文档..."
                      : startingCompileVid === activeVault.id
                        ? "正在启动整理..."
                        : `AI 整理新文档并更新索引${
                            activePendingCount > 0 ? ` (${activePendingCount})` : ""
                          }`}
                  </button>

                  {activeCompileJob?.status !== "running" &&
                    (llmCompiler?.max_items_per_run ?? 0) > 0 &&
                    activePendingCount > (llmCompiler?.max_items_per_run ?? 0) && (
                      <p className="text-[11px] leading-relaxed text-[var(--ink-muted)]">
                        当前限制每次最多整理 {llmCompiler?.max_items_per_run} 篇，可在顶部「整理模型设置」切换为「全部跑完」
                      </p>
                    )}

                  {/* Collapsible Pending Queue Detail */}
                  {activePendingCount > 0 &&
                    compilePlan &&
                    compilePlan.vaultId === activeVault.id && (
                      <div className="overflow-hidden rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)]">
                        <button
                          type="button"
                          onClick={() => setQueueOpen((o) => !o)}
                          className="flex w-full items-center justify-between px-3 py-2 text-left text-xs font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-subtle)]"
                        >
                          <span>
                            待整理文件（新增 {compilePlan.uncompiled_sources.length}
                            {(compilePlan.cluster_count ?? 0) > 0 &&
                            (compilePlan.cluster_count ?? 0) < compilePlan.uncompiled_sources.length
                              ? ` → 归并 ${compilePlan.cluster_count} 篇`
                              : ""}{" "}
                            · 需更新 {compilePlan.stale_pages.length}）
                          </span>
                          {queueOpen ? (
                            <ChevronDown className="h-3.5 w-3.5 text-[var(--accent)]" />
                          ) : (
                            <ChevronRight className="h-3.5 w-3.5 text-[var(--ink-muted)]" />
                          )}
                        </button>
                        {queueOpen && (
                          <div className="max-h-40 space-y-1 overflow-y-auto border-t border-[var(--border-subtle)] bg-[var(--bg-subtle)] p-2.5 font-mono text-xs">
                            {compilePlan.uncompiled_sources.slice(0, 15).map((s) => (
                              <div
                                key={`u-${s}`}
                                className="truncate text-amber-700 dark:text-amber-300"
                              >
                                [新增] {s}
                              </div>
                            ))}
                            {compilePlan.stale_pages.slice(0, 10).map((p) => (
                              <div key={`s-${p}`} className="truncate text-[var(--accent)]">
                                [需更新] {p}
                              </div>
                            ))}
                          </div>
                        )}
                      </div>
                    )}

                  <button
                    type="button"
                    onClick={() => void chooseFolder("mount")}
                    className="inline-flex w-full items-center justify-center gap-1.5 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] py-2 font-semibold text-[var(--ink-primary)] hover:bg-[var(--bg-subtle)]"
                  >
                    <FolderInput className="h-3.5 w-3.5 text-[var(--accent)]" />
                    挂载更多文件夹（零拷贝只读）
                  </button>

                  {/* Source Mapping & Extra Mounts Panel */}
                  <div className="space-y-2 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-3">
                    <div className="flex items-center justify-between">
                      <span className="flex items-center gap-1.5 font-bold text-[var(--ink-secondary)]">
                        <HardDrive className="h-3.5 w-3.5 text-[var(--accent)]" />
                        源目录与挂载点
                      </span>
                      <span className="text-[11px] text-[var(--ink-muted)]">只读映射</span>
                    </div>

                    {/* Primary Source Root */}
                    <div className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-subtle)] p-2">
                      <div className="flex items-center justify-between gap-1.5">
                        <span className="flex items-center gap-1.5 font-semibold text-[var(--ink-primary)]">
                          <span
                            className={`h-2 w-2 rounded-full ${
                              activeVault.source_available === false
                                ? "bg-rose-500"
                                : "bg-emerald-500"
                            }`}
                          />
                          主源目录
                        </span>
                        <div className="flex items-center gap-1">
                          {activeVault.storage_mode === "managed" && (
                            <button
                              type="button"
                              onClick={() => void chooseFolder("relink")}
                              className="inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[11px] font-medium text-[var(--accent)] hover:bg-[var(--accent-soft)]"
                              title="原文件夹移动或改名后重新绑定路径，无需重新整理"
                            >
                              <Link2 className="h-3 w-3" /> 重定位
                            </button>
                          )}
                          <button
                            type="button"
                            onClick={() =>
                              void handleOpenOrCopyPath(
                                activeVault.sources_path || activeVault.path,
                                "主源目录路径",
                              )
                            }
                            className="rounded p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-surface)] hover:text-[var(--ink-primary)]"
                            title={isTauriRuntime() ? "打开目录" : "复制路径"}
                          >
                            {isTauriRuntime() ? (
                              <ExternalLink className="h-3 w-3" />
                            ) : (
                              <Copy className="h-3 w-3" />
                            )}
                          </button>
                        </div>
                      </div>
                      <div className="mt-1 truncate font-mono text-[11px] text-[var(--ink-muted)]">
                        {activeVault.sources_path || activeVault.path}
                      </div>
                    </div>

                    {/* Extra Zero-Copy Mounts */}
                    {(activeVault.source_mounts || []).map((mnt) => (
                      <div
                        key={mnt.name}
                        className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-subtle)] p-2"
                      >
                        <div className="flex items-center justify-between gap-1.5">
                          <span className="flex min-w-0 items-center gap-1.5 font-mono font-semibold text-[var(--ink-primary)]">
                            <span
                              className={`h-2 w-2 shrink-0 rounded-full ${
                                mnt.available ? "bg-emerald-500" : "bg-rose-500"
                              }`}
                            />
                            <span className="truncate">{mnt.name}/</span>
                          </span>
                          <div className="flex shrink-0 items-center gap-1">
                            <button
                              type="button"
                              onClick={() => void chooseFolder("relink", mnt.name)}
                              className="rounded p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-surface)] hover:text-[var(--accent)]"
                              title="重定位此挂载目录"
                            >
                              <Link2 className="h-3 w-3" />
                            </button>
                            <button
                              type="button"
                              onClick={() => void handleUnmountFolder(activeVault.id, mnt.name)}
                              className="rounded p-1 text-[var(--ink-muted)] hover:bg-rose-50 hover:text-rose-600 dark:hover:bg-rose-950/50 dark:hover:text-rose-400"
                              title="取消挂载（不删除原文件夹）"
                            >
                              <Unlink className="h-3 w-3" />
                            </button>
                          </div>
                        </div>
                        <div className="mt-1 truncate font-mono text-[11px] text-[var(--ink-muted)]">
                          {mnt.path}
                        </div>
                      </div>
                    ))}
                  </div>

                  <div className="grid grid-cols-2 gap-2">
                    <button
                      type="button"
                      onClick={() => void handleAsyncSync(activeVault.id, true)}
                      className="inline-flex items-center justify-center gap-1.5 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] py-2 font-semibold text-[var(--ink-secondary)] hover:bg-[var(--bg-subtle)]"
                    >
                      <RefreshCw className="h-3.5 w-3.5 text-[var(--accent)]" /> 重建全部索引
                    </button>
                    <button
                      type="button"
                      onClick={() => void handleLint(activeVault.id)}
                      className="inline-flex items-center justify-center gap-1.5 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] py-2 font-semibold text-[var(--ink-secondary)] hover:bg-[var(--bg-subtle)]"
                    >
                      <ShieldAlert className="h-3.5 w-3.5 text-amber-500" /> 检查文档完整性
                    </button>
                  </div>

                  {lintReport && lintReport.vaultId === activeVault.id && (
                    <div
                      className={`rounded-xl border p-3 ${
                        lintReport.ok
                          ? "border-emerald-200 bg-emerald-50 text-emerald-900 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-300"
                          : "border-rose-200 bg-rose-50 text-rose-900 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300"
                      }`}
                    >
                      <div className="font-semibold">
                        {lintReport.ok
                          ? `检查通过（0 个问题，${lintReport.warning_count} 条提醒）`
                          : `发现 ${lintReport.error_count} 处异常，${lintReport.warning_count} 条提醒`}
                      </div>
                      {lintReport.errors.slice(0, 3).map((er, i) => (
                        <div key={i} className="mt-1 truncate font-mono text-xs">
                          {er.file}: {er.detail}
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}

              {/* Sample Sources Quick Jump */}
              {(activeVault.sample_sources || []).length > 0 && (
                <div>
                  <div className="mb-1.5 font-bold text-[var(--ink-secondary)]">部分已收录文档</div>
                  <div className="space-y-1 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-2.5">
                    {(activeVault.sample_sources || []).slice(0, 6).map((src) => (
                      <button
                        key={src}
                        type="button"
                        onClick={() => {
                          const base = (src.split("/").pop() || src).replace(
                            /\.[a-zA-Z0-9]+$/,
                            "",
                          );
                          onOpenPlayground(activeVault.id, base);
                        }}
                        className="flex w-full items-center justify-between gap-2 rounded-md px-2 py-1.5 text-left font-mono text-xs text-[var(--ink-secondary)] hover:bg-[var(--accent-soft)] hover:text-[var(--accent)]"
                      >
                        <span className="truncate">{src}</span>
                        <Sparkles className="h-3 w-3 shrink-0 text-[var(--accent)]" />
                      </button>
                    ))}
                  </div>
                </div>
              )}

              {/* Remote Connection & Token Management (for kind === "remote") */}
              {activeVault.kind === "remote" && (() => {
                const egressBadge = formatRemoteEgressBadge(activeVault.llm_egress);
                const descInputId = `remote-desc-${activeVault.id}`;
                const isActiveAccessRevoked =
                  !activeVault.disconnected && Boolean(activeVault.access_revoked);
                return (
                <div className="space-y-3 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-3.5">
                  <div className="flex items-center justify-between gap-2">
                    <span className="flex items-center gap-1.5 font-bold text-[var(--ink-primary)]">
                      <KeyRound className="h-3.5 w-3.5 text-[var(--accent)]" />
                      远程连接与密钥管理
                    </span>
                    <span
                      className={`rounded-md px-2 py-0.5 text-[11px] font-semibold ${
                        activeVault.disconnected
                          ? "bg-slate-200 text-slate-600 dark:bg-slate-800 dark:text-slate-400"
                          : isActiveAccessRevoked
                            ? "bg-amber-100 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300"
                            : activeVault.ready
                              ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300"
                              : "bg-rose-100 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300"
                      }`}
                    >
                      {activeVault.disconnected ? "已断开" : isActiveAccessRevoked ? "权限已收回" : activeVault.ready ? "已连接" : "连接异常"}
                    </span>
                  </div>

                  <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
                    {activeVault.sensitive && (
                      <span className="inline-flex items-center gap-1 rounded-md bg-amber-100 px-2 py-0.5 font-semibold text-amber-800 dark:bg-amber-950/60 dark:text-amber-300">
                        <Lock className="h-3 w-3" aria-hidden="true" />
                        敏感库
                      </span>
                    )}
                    <span className={`rounded-md px-2 py-0.5 font-semibold ${egressBadge.cls}`}>
                      {egressBadge.label}
                    </span>
                  </div>

                  {activeVault.disconnected ? (
                    <div className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-muted)]/60 px-2.5 py-2 text-[11px] leading-relaxed text-[var(--ink-muted)]">
                      该远程知识库已手动断开，当前不可用于问答与 AI 工具；已保留网关地址与密钥，可随时一键重连。
                    </div>
                  ) : isActiveAccessRevoked ? (
                    <div className="flex items-start gap-1.5 rounded-lg border border-amber-200 bg-amber-50 px-2.5 py-2 text-[11px] leading-relaxed text-amber-800 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-300">
                      <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                      <span>
                        {activeVault.access_revoked_reason || "服务端令牌已收回该知识库的访问权限"}。已自动从 AI 工具与内置问答摘除；恢复授权后将自动重连。
                      </span>
                    </div>
                  ) : (
                    !activeVault.ready &&
                    activeVault.online_error && (
                      <div className="flex items-start gap-1.5 rounded-lg border border-rose-200 bg-rose-50 px-2.5 py-2 text-[11px] leading-relaxed text-rose-800 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300">
                        <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                        <span>{activeVault.online_error}</span>
                      </div>
                    )
                  )}

                  <div className="space-y-1.5 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-subtle)] p-2.5 text-[11px]">
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-[var(--ink-muted)]">授权账号</span>
                      <span className="font-mono font-semibold text-[var(--ink-primary)]">
                        {activeVault.remote_uid || "—"}
                        {(activeVault.remote_groups || []).length > 0
                          ? ` (${(activeVault.remote_groups || []).join(", ")})`
                          : ""}
                      </span>
                    </div>
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-[var(--ink-muted)]">当前密钥</span>
                      <span className="font-mono text-[var(--ink-primary)]">
                        {activeVault.token_masked || "未配置"}
                      </span>
                    </div>
                    {activeVault.mcp_url && (
                      <div className="pt-1">
                        <div className="flex items-center justify-between">
                          <span className="text-[var(--ink-muted)]">MCP 地址</span>
                          <button
                            type="button"
                            onClick={() => {
                              void copyToClipboard(activeVault.mcp_url || "").then((ok) => {
                                if (ok) onToast("info", "已复制 MCP 地址");
                              });
                            }}
                            className="inline-flex items-center gap-1 font-medium text-[var(--accent)] hover:underline"
                          >
                            <Copy className="h-3 w-3" /> 复制
                          </button>
                        </div>
                        <div className="mt-0.5 truncate font-mono text-[11px] text-[var(--ink-secondary)]">
                          {activeVault.mcp_url}
                        </div>
                      </div>
                    )}
                  </div>

                  {activeVault.disconnected || isActiveAccessRevoked ? (
                    <div className="grid grid-cols-2 gap-2">
                      <button
                        type="button"
                        disabled={Boolean(remoteBusy)}
                        onClick={() => void handleReconnectRemote()}
                        className="inline-flex items-center justify-center gap-1.5 rounded-lg bg-[var(--accent)] py-1.5 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                      >
                        {remoteBusy === "reconnect" ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : isActiveAccessRevoked ? (
                          <RefreshCw className="h-3.5 w-3.5" />
                        ) : (
                          <Link2 className="h-3.5 w-3.5" />
                        )}
                        {remoteBusy === "reconnect"
                          ? isActiveAccessRevoked
                            ? "检测中..."
                            : "重连中..."
                          : isActiveAccessRevoked
                            ? "重新检测"
                            : "一键重连"}
                      </button>
                      <button
                        type="button"
                        disabled={Boolean(remoteBusy)}
                        onClick={() => setRemoveTarget(activeVault)}
                        className="inline-flex items-center justify-center gap-1.5 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] py-1.5 font-semibold text-[var(--ink-secondary)] hover:border-rose-300 hover:bg-rose-50 hover:text-rose-700 dark:hover:border-rose-800 dark:hover:bg-rose-950/35 dark:hover:text-rose-300 disabled:opacity-50"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                        彻底移除
                      </button>
                    </div>
                  ) : (
                    <div className="grid grid-cols-2 gap-2">
                      <button
                        type="button"
                        disabled={Boolean(remoteBusy)}
                        onClick={() => void handleTestRemote()}
                        className="inline-flex items-center justify-center gap-1.5 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] py-1.5 font-semibold text-[var(--ink-secondary)] hover:bg-[var(--bg-subtle)] disabled:opacity-50"
                      >
                        {remoteBusy === "test" ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent)]" />
                        ) : (
                          <RefreshCw className="h-3.5 w-3.5 text-[var(--accent)]" />
                        )}
                        测试连接
                      </button>
                      <button
                        type="button"
                        disabled={Boolean(remoteBusy)}
                        onClick={() => void handleDisconnectRemote()}
                        className="inline-flex items-center justify-center gap-1.5 rounded-lg border border-rose-200 bg-rose-50/70 py-1.5 font-semibold text-rose-700 hover:bg-rose-100 dark:border-rose-800 dark:bg-rose-950/35 dark:text-rose-300 disabled:opacity-50"
                      >
                        {remoteBusy === "disconnect" ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <Unlink className="h-3.5 w-3.5" />
                        )}
                        {remoteBusy === "disconnect" ? "断开中..." : "断开连接"}
                      </button>
                    </div>
                  )}

                  <div className="space-y-1.5 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-subtle)] p-2.5 text-[11px]">
                    <div className="font-semibold text-[var(--ink-primary)]">
                      远端自带领域画像（AI 路由用）
                    </div>
                    {activeVault.domain_profile?.domain ||
                    (activeVault.domain_profile?.entity_hints || []).length > 0 ||
                    activeVault.domain_profile?.query_tips ? (
                      <div className="space-y-1 leading-relaxed text-[var(--ink-secondary)]">
                        {activeVault.domain_profile?.domain && (
                          <div>
                            <span className="text-[var(--ink-muted)]">领域：</span>
                            <span>{activeVault.domain_profile.domain}</span>
                          </div>
                        )}
                        {(activeVault.domain_profile?.entity_hints || []).length > 0 && (
                          <div className="flex flex-wrap items-center gap-1">
                            <span className="text-[var(--ink-muted)]">关键词：</span>
                            {(activeVault.domain_profile?.entity_hints || []).map((hint) => (
                              <span
                                key={hint}
                                className="rounded bg-[var(--bg-surface)] px-1.5 py-0.5 text-[10px] text-[var(--ink-primary)] ring-1 ring-[var(--border-subtle)]"
                              >
                                {hint}
                              </span>
                            ))}
                          </div>
                        )}
                        {activeVault.domain_profile?.query_tips && (
                          <div>
                            <span className="text-[var(--ink-muted)]">检索提示：</span>
                            <span>{activeVault.domain_profile.query_tips}</span>
                          </div>
                        )}
                      </div>
                    ) : (
                      <div className="text-[var(--ink-muted)]">
                        远端网关暂未提供领域画像，可在下方填写备注兜底。
                      </div>
                    )}
                  </div>

                  <div className="space-y-1.5 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-subtle)] p-2.5">
                    <div className="flex items-center justify-between gap-2">
                      <label
                        htmlFor={descInputId}
                        className="font-semibold text-[var(--ink-primary)]"
                      >
                        问答路由备注（≤120字）
                      </label>
                      <span className="font-mono text-[11px] text-[var(--ink-muted)]">
                        {remoteDescInput.length}/120
                      </span>
                    </div>
                    <textarea
                      id={descInputId}
                      rows={2}
                      maxLength={120}
                      value={remoteDescInput}
                      onChange={(e) => setRemoteDescInput(e.target.value)}
                      placeholder="例如：公司研发规范与网关接口文档（留空保存可清除）"
                      className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)] placeholder:text-[var(--ink-muted)] focus-visible:outline-2 focus-visible:outline-[var(--accent)]"
                    />
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-[11px] text-[var(--ink-muted)]">
                        与远端领域画像一并生效（追加为补充说明），供问答选库路由参考
                      </span>
                      <button
                        type="button"
                        disabled={remoteDescBusy}
                        onClick={() => void handleSaveRemoteDescription()}
                        className="inline-flex items-center gap-1 rounded-lg bg-[var(--accent)] px-2.5 py-1 text-[11px] font-semibold text-white hover:bg-[var(--accent-hover)] focus-visible:outline-2 focus-visible:outline-[var(--accent)] disabled:opacity-50"
                      >
                        {remoteDescBusy ? (
                          <Loader2 className="h-3 w-3 animate-spin" aria-hidden="true" />
                        ) : (
                          <Check className="h-3 w-3" aria-hidden="true" />
                        )}
                        {remoteDescBusy ? "保存中..." : "保存备注"}
                      </button>
                    </div>
                  </div>

                  <details open={!activeVault.ready} className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-subtle)] p-2.5">
                    <summary className="flex cursor-pointer list-none items-center justify-between font-semibold text-[var(--ink-primary)] focus-visible:outline-2 focus-visible:outline-[var(--accent)]">
                      <span>更新访问密钥 / 网关地址</span>
                      <ChevronDown className="h-3.5 w-3.5 text-[var(--ink-muted)]" />
                    </summary>

                    <form
                      method="POST"
                      onSubmit={(e) => {
                        e.preventDefault();
                        void handleUpdateRemote();
                      }}
                      className="mt-2.5 space-y-2.5 border-t border-[var(--border-subtle)] pt-2.5"
                    >
                      <div>
                        <label
                          htmlFor={`vault-remote-url-${activeVault.id}`}
                          className="mb-1 block font-medium text-[var(--ink-secondary)]"
                        >
                          网关地址
                        </label>
                        <input
                          id={`vault-remote-url-${activeVault.id}`}
                          name="gateway_url"
                          type="url"
                          value={remoteGatewayInput}
                          onChange={(e) => setRemoteGatewayInput(e.target.value)}
                          placeholder="http://100.64.195.4:8090"
                          className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs text-[var(--ink-primary)] focus-visible:outline-2 focus-visible:outline-[var(--accent)]"
                        />
                      </div>
                      <div>
                        <label
                          htmlFor={`vault-remote-tok-${activeVault.id}`}
                          className="mb-1 block font-medium text-[var(--ink-secondary)]"
                        >
                          新访问密钥（仅改地址时可留空）
                        </label>
                        <div className="relative flex items-center">
                          <input
                            id={`vault-remote-tok-${activeVault.id}`}
                            name="token"
                            type={remoteShowToken ? "text" : "password"}
                            value={remoteTokenInput}
                            onChange={(e) => setRemoteTokenInput(e.target.value)}
                            placeholder="粘贴服务端新发放的 wctx_..."
                            className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] py-1.5 pr-8 pl-2.5 font-mono text-xs text-[var(--ink-primary)] focus-visible:outline-2 focus-visible:outline-[var(--accent)]"
                          />
                          <button
                            type="button"
                            aria-label={remoteShowToken ? "隐藏密钥" : "显示密钥"}
                            onClick={() => setRemoteShowToken((s) => !s)}
                            className="absolute right-2 text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
                          >
                            {remoteShowToken ? (
                              <EyeOff className="h-3.5 w-3.5" />
                            ) : (
                              <Eye className="h-3.5 w-3.5" />
                            )}
                          </button>
                        </div>
                      </div>
                      <label className="flex cursor-pointer items-center gap-1.5 text-[11px] text-[var(--ink-secondary)]">
                        <input
                          type="checkbox"
                          checked={remoteSyncClients}
                          onChange={(e) => setRemoteSyncClients(e.target.checked)}
                        />
                        <span>同时同步更新已连接的 AI 工具配置</span>
                      </label>
                      <button
                        type="submit"
                        disabled={Boolean(remoteBusy)}
                        className="inline-flex w-full items-center justify-center gap-1.5 rounded-lg bg-[var(--accent)] py-1.5 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                      >
                        {remoteBusy === "update" ? (
                          <Loader2 className="h-3.5 w-3.5 animate-spin" />
                        ) : (
                          <Check className="h-3.5 w-3.5" />
                        )}
                        {remoteBusy === "update" ? "验证更新中..." : "验证并更新密钥"}
                      </button>
                    </form>
                  </details>
                </div>
                );
              })()}

              {/* Collapsible Technical Details (Collapsed by Default) */}
              <div className="overflow-hidden rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)]">
                <button
                  type="button"
                  onClick={() => setShowMeta((v) => !v)}
                  className="flex w-full items-center justify-between px-3.5 py-2.5 text-left font-semibold text-[var(--ink-secondary)] hover:bg-[var(--bg-subtle)]"
                >
                  <span>查看详细信息</span>
                  {showMeta ? (
                    <ChevronDown className="h-3.5 w-3.5 text-[var(--accent)]" />
                  ) : (
                    <ChevronRight className="h-3.5 w-3.5 text-[var(--ink-muted)]" />
                  )}
                </button>
                {showMeta && (
                  <div className="divide-y divide-[var(--border-subtle)] border-t border-[var(--border-subtle)] px-3.5">
                    <div className="flex items-center justify-between py-2">
                      <span className="text-[var(--ink-muted)]">来源类型</span>
                      <span className="font-semibold text-[var(--ink-primary)]">
                        {activeVault.kind === "remote"
                          ? "其他电脑共享"
                          : activeVault.storage_mode === "managed"
                            ? "零侵入托管（原目录只读）"
                            : "原地自包含目录"}
                      </span>
                    </div>
                    {activeVault.kind === "local" && (
                      <div className="py-2">
                        <div className="flex items-center justify-between">
                          <span className="text-[var(--ink-muted)]">工作区目录</span>
                          <button
                            type="button"
                            onClick={() =>
                              void handleOpenOrCopyPath(
                                activeVault.workspace_path || activeVault.path,
                                "工作区路径",
                              )
                            }
                            className="inline-flex items-center gap-1 font-medium text-[var(--accent)] hover:underline"
                          >
                            {isTauriRuntime() ? "打开工作区" : "复制路径"}
                          </button>
                        </div>
                        <div className="mt-0.5 truncate font-mono text-[11px] text-[var(--ink-secondary)]">
                          {activeVault.workspace_path || activeVault.path}
                        </div>
                      </div>
                    )}
                    <div className="flex items-center justify-between py-2">
                      <span className="text-[var(--ink-muted)]">标识 ID</span>
                      <span className="font-mono font-semibold text-[var(--ink-primary)]">
                        {activeVault.id}
                      </span>
                    </div>
                    <div className="flex items-center justify-between py-2">
                      <span className="text-[var(--ink-muted)]">目录格式</span>
                      <span className="font-semibold text-[var(--ink-primary)]">
                        {activeVault.layout === "en" ? "英文目录" : "中文目录"}
                      </span>
                    </div>
                    <div className="flex items-center justify-between py-2">
                      <span className="text-[var(--ink-muted)]">索引版本</span>
                      <span className="max-w-[170px] truncate font-mono text-[var(--ink-primary)]">
                        {activeVault.generation_id || "—"}
                      </span>
                    </div>
                    {(() => {
                      const activeTimes = resolveVaultTimestamps(activeVault);
                      return (
                        <>
                          <div className="flex items-center justify-between py-2">
                            <span className="text-[var(--ink-muted)]">最新更新时间</span>
                            <span className="font-mono text-[var(--ink-primary)]">
                              {activeTimes.updatedAt
                                ? formatShanghaiDateTime(activeTimes.updatedAt)
                                : "—"}
                            </span>
                          </div>
                          <div className="flex items-center justify-between py-2">
                            <span className="text-[var(--ink-muted)]">创建时间</span>
                            <span className="font-mono text-[var(--ink-primary)]">
                              {activeTimes.createdAt
                                ? formatShanghaiDateTime(activeTimes.createdAt)
                                : "—"}
                            </span>
                          </div>
                        </>
                      );
                    })()}
                  </div>
                )}
              </div>
            </>
          ) : null}
        </div>
      </aside>

      <AddVaultSourceModal
        open={addSourceModalOpen}
        imaStatus={imaStatus}
        dingtalkStatus={dingtalkStatus}
        nasStatus={nasStatus}
        svnStatus={svnStatus}
        feishuStatus={feishuStatus}
        onClose={() => setAddSourceModalOpen(false)}
        onSelectSource={(sourceId: VaultSourceId) => {
          setAddSourceModalOpen(false);
          if (sourceId === "local") {
            void chooseFolder("onboard");
          } else if (sourceId === "ima") {
            setImaModalOpen(true);
          } else if (sourceId === "dingtalk") {
            const dtReady = Boolean(
              dingtalkStatus?.authenticated && !dingtalkStatus?.needs_profile_pick,
            );
            setDingtalkInitialTab(dtReady ? "wiki" : "account");
            setDingtalkModalOpen(true);
          } else if (sourceId === "nas") {
            setNasInitialConnId("");
            setNasModalOpen(true);
          } else if (sourceId === "svn") {
            setSvnInitialConnId("");
            setSvnModalOpen(true);
          } else if (sourceId === "feishu") {
            setFeishuInitialConnId("");
            setFeishuModalOpen(true);
          }
        }}
      />

      <FeishuConnectModal
        open={feishuModalOpen}
        initialConnectionId={feishuInitialConnId}
        onClose={() => {
          setFeishuModalOpen(false);
          refreshIntegrationsStatus();
        }}
        onConnected={(vid, job) => {
          if (vid && job?.job_id && job.status === "running") {
            onTrackSyncJob(vid, job);
          }
          void onRefresh();
          refreshIntegrationsStatus();
          if (vid) onSelectVault(vid);
        }}
        onToast={onToast}
      />

      <NasConnectModal
        open={nasModalOpen}
        initialConnectionId={nasInitialConnId}
        onClose={() => {
          setNasModalOpen(false);
          refreshIntegrationsStatus();
        }}
        onConnected={(vid, job) => {
          if (vid && job?.job_id && job.status === "running") {
            onTrackSyncJob(vid, job);
          }
          void onRefresh();
          refreshIntegrationsStatus();
          if (vid) onSelectVault(vid);
        }}
        onToast={onToast}
      />

      <SvnConnectModal
        open={svnModalOpen}
        initialConnectionId={svnInitialConnId}
        onClose={() => {
          setSvnModalOpen(false);
          refreshIntegrationsStatus();
        }}
        onConnected={(vid, job) => {
          if (vid && job?.job_id && job.status === "running") {
            onTrackSyncJob(vid, job);
          }
          void onRefresh();
          refreshIntegrationsStatus();
          if (vid) onSelectVault(vid);
        }}
        onToast={onToast}
      />

      <ImaConnectModal
        open={imaModalOpen}
        onClose={() => {
          setImaModalOpen(false);
          refreshIntegrationsStatus();
        }}
        onConnected={(vid, job) => {
          if (vid && job?.job_id && job.status === "running") {
            onTrackSyncJob(vid, job);
          }
          void onRefresh();
          refreshIntegrationsStatus();
          if (vid) onSelectVault(vid);
        }}
        onToast={onToast}
      />

      <DingTalkConnectModal
        open={dingtalkModalOpen}
        initialTab={dingtalkInitialTab}
        onClose={() => {
          setDingtalkModalOpen(false);
          refreshIntegrationsStatus();
        }}
        onConnected={(vid, job) => {
          if (vid && job?.job_id && job.status === "running") {
            onTrackSyncJob(vid, job);
          }
          void onRefresh();
          refreshIntegrationsStatus();
          if (vid) onSelectVault(vid);
        }}
        onAuthChanged={() => {
          refreshIntegrationsStatus();
        }}
        onToast={onToast}
      />

      {importContentOpen && activeVault && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4 backdrop-blur-[2px]">
          <div className="flex max-h-[88vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] shadow-2xl">
            <div className="flex items-center justify-between border-b border-[var(--border-default)] px-5 py-3.5">
              <div className="flex items-center gap-2">
                <FileText className="h-4 w-4 text-indigo-600 dark:text-indigo-400" />
                <div>
                  <h3 className="text-sm font-bold text-[var(--ink-primary)]">粘贴 HTML / Markdown 内容入库</h3>
                  <p className="text-[11px] text-[var(--ink-muted)]">
                    目标知识库：{activeVault.name} · 自动清洗危险标签与脚本并按正文哈希去重（不改写原文件夹）
                  </p>
                </div>
              </div>
              <button
                type="button"
                onClick={() => setImportContentOpen(false)}
                className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <form
              onSubmit={async (e) => {
                e.preventDefault();
                if (!importContentRaw.trim()) {
                  onToast("error", "请粘贴需要入库的 HTML 或 Markdown 正文");
                  return;
                }
                setImportContentSubmitting(true);
                setImportContentResult(null);
                try {
                  const res = await api.importVaultContent({
                    vault_id: activeVault.id,
                    content: importContentRaw,
                    source_url: importContentUrl.trim(),
                    title: importContentTitle.trim(),
                    content_format: importContentFormat,
                    folder: importContentFolder.trim(),
                    overwrite: importContentOverwrite,
                  });
                  setImportContentResult(res);
                  if (res.imported_count > 0) {
                    onToast("success", `已安全入库「${res.title}」（${res.chars ?? 0} 字）`);
                    void onRefresh();
                  } else {
                    onToast("info", res.reason || "相同内容已入库（自动去重跳过）");
                  }
                } catch (err) {
                  onToast("error", err instanceof Error ? err.message : String(err));
                } finally {
                  setImportContentSubmitting(false);
                }
              }}
              className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4"
            >
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                <div>
                  <label className="mb-1 block text-xs font-semibold text-[var(--ink-secondary)]">
                    标题（可选）
                  </label>
                  <input
                    type="text"
                    value={importContentTitle}
                    onChange={(e) => setImportContentTitle(e.target.value)}
                    placeholder="留空则自动提取"
                    className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-3 py-1.5 text-xs text-[var(--ink-primary)] placeholder:text-[var(--ink-muted)] focus:border-[var(--accent)] focus:outline-none"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-xs font-semibold text-[var(--ink-secondary)]">
                    内容格式
                  </label>
                  <select
                    value={importContentFormat}
                    onChange={(e) =>
                      setImportContentFormat(e.target.value as "auto" | "html" | "markdown")
                    }
                    className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-3 py-1.5 text-xs text-[var(--ink-primary)]"
                  >
                    <option value="auto">自动识别（推荐）</option>
                    <option value="markdown">Markdown</option>
                    <option value="html">HTML 片段 / 网页源码</option>
                  </select>
                </div>
                <div>
                  <label className="mb-1 block text-xs font-semibold text-[var(--ink-secondary)]">
                    保存子目录（可选）
                  </label>
                  <input
                    type="text"
                    value={importContentFolder}
                    onChange={(e) => setImportContentFolder(e.target.value)}
                    placeholder="留空默认存入 网页剪藏"
                    className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-3 py-1.5 text-xs text-[var(--ink-primary)] placeholder:text-[var(--ink-muted)] focus:border-[var(--accent)] focus:outline-none"
                  />
                </div>
              </div>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label className="mb-1 block text-xs font-semibold text-[var(--ink-secondary)]">
                    来源链接（可选）
                  </label>
                  <input
                    type="text"
                    value={importContentUrl}
                    onChange={(e) => setImportContentUrl(e.target.value)}
                    placeholder="https://..."
                    className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-3 py-1.5 font-mono text-xs text-[var(--ink-primary)] placeholder:text-[var(--ink-muted)] focus:border-[var(--accent)] focus:outline-none"
                  />
                </div>
                <div className="flex items-end pb-1">
                  <label className="inline-flex cursor-pointer items-center gap-2 text-xs text-[var(--ink-secondary)]">
                    <input
                      type="checkbox"
                      checked={importContentOverwrite}
                      onChange={(e) => setImportContentOverwrite(e.target.checked)}
                      className="rounded border-[var(--border-strong)]"
                    />
                    若正文或来源链接已存在则覆盖更新
                  </label>
                </div>
              </div>
              <div>
                <label className="mb-1.5 block text-xs font-semibold text-[var(--ink-secondary)]">
                  粘贴 HTML 或 Markdown 正文
                </label>
                <textarea
                  rows={8}
                  value={importContentRaw}
                  onChange={(e) => setImportContentRaw(e.target.value)}
                  placeholder={"粘贴网页 HTML 源码（如需要登录才能查看的文档）或 Markdown 笔记正文..."}
                  className="w-full rounded-xl border border-[var(--border-strong)] bg-[var(--bg-subtle)] p-3 font-mono text-xs leading-relaxed text-[var(--ink-primary)] placeholder:text-[var(--ink-muted)] focus:border-[var(--accent)] focus:outline-none"
                />
              </div>
              {importContentResult && (
                <div className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-3 text-xs">
                  <div className="flex items-center justify-between gap-2 font-semibold text-[var(--ink-primary)]">
                    <span className="truncate">{importContentResult.title}</span>
                    <span
                      className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                        importContentResult.status === "imported"
                          ? "bg-emerald-100 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300"
                          : "bg-amber-100 text-amber-700 dark:bg-amber-950/60 dark:text-amber-300"
                      }`}
                    >
                      {importContentResult.status === "imported" ? "已入库" : "已去重跳过"}
                    </span>
                  </div>
                  <div className="mt-1 truncate font-mono text-[11px] text-[var(--ink-muted)]">
                    {importContentResult.rel_path} · 格式 {importContentResult.content_format}
                    {importContentResult.chars ? ` · ${importContentResult.chars} 字` : ""}
                    {importContentResult.reason ? ` · ${importContentResult.reason}` : ""}
                  </div>
                </div>
              )}
              <div className="flex items-center justify-end gap-2 border-t border-[var(--border-subtle)] pt-3">
                <button
                  type="button"
                  onClick={() => setImportContentOpen(false)}
                  className="rounded-lg border border-[var(--border-strong)] px-3.5 py-2 text-xs font-semibold text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                >
                  关闭
                </button>
                <button
                  type="submit"
                  disabled={importContentSubmitting || !importContentRaw.trim()}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-4 py-2 text-xs font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                >
                  {importContentSubmitting ? (
                    <>
                      <Loader2 className="h-3.5 w-3.5 animate-spin" /> 清洗入库中...
                    </>
                  ) : (
                    <>
                      <FileText className="h-3.5 w-3.5" /> 确认安全入库
                    </>
                  )}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {importUrlOpen && activeVault && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4 backdrop-blur-[2px]">
          <div className="flex max-h-[88vh] w-full max-w-xl flex-col overflow-hidden rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] shadow-2xl">
            <div className="flex items-center justify-between border-b border-[var(--border-default)] px-5 py-3.5">
              <div className="flex items-center gap-2">
                <Globe className="h-4 w-4 text-emerald-600" />
                <div>
                  <h3 className="text-sm font-bold text-[var(--ink-primary)]">粘贴网页 / 公众号链接入库</h3>
                  <p className="text-[11px] text-[var(--ink-muted)]">
                    目标知识库：{activeVault.name} · 自动抽取正文转 Markdown 并按链接哈希去重
                  </p>
                </div>
              </div>
              <button
                type="button"
                onClick={() => setImportUrlOpen(false)}
                className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <form
              onSubmit={async (e) => {
                e.preventDefault();
                const matches = importUrlRaw.match(/https?:\/\/[^\s"'<>()\[\]]+/gi) || [];
                const urls = Array.from(
                  new Set(matches.map((m) => m.replace(/[，。；、！？,.;!?]+$/, "").trim()).filter(Boolean)),
                );
                if (urls.length === 0) {
                  onToast("error", "请至少粘贴一个有效的 http:// 或 https:// 链接");
                  return;
                }
                setImportUrlSubmitting(true);
                setImportUrlResult(null);
                try {
                  const res = await api.importVaultUrls({
                    vault_id: activeVault.id,
                    urls,
                    folder: importUrlFolder.trim(),
                    overwrite: importUrlOverwrite,
                  });
                  setImportUrlResult(res);
                  if (res.imported_count > 0) {
                    onToast(
                      "success",
                      `已入库 ${res.imported_count} 篇网页${res.skipped_count > 0 ? `，自动去重跳过 ${res.skipped_count} 篇` : ""}`,
                    );
                    void onRefresh();
                  } else if (res.skipped_count > 0 && res.error_count === 0) {
                    onToast("info", `全部 ${res.skipped_count} 个链接已入库（自动去重跳过）`);
                  } else {
                    onToast("error", `导入完成：成功 ${res.imported_count}，失败 ${res.error_count}`);
                  }
                } catch (err) {
                  onToast("error", err instanceof Error ? err.message : String(err));
                } finally {
                  setImportUrlSubmitting(false);
                }
              }}
              className="flex-1 space-y-4 overflow-y-auto px-5 py-4"
            >
              <div>
                <label className="mb-1.5 block text-xs font-semibold text-[var(--ink-secondary)]">
                  网页或微信公众号链接（支持批量粘贴，每行一个，最多 20 条）
                </label>
                <textarea
                  rows={5}
                  value={importUrlRaw}
                  onChange={(e) => setImportUrlRaw(e.target.value)}
                  placeholder={"https://mp.weixin.qq.com/s/...\nhttps://example.com/article"}
                  className="w-full rounded-xl border border-[var(--border-strong)] bg-[var(--bg-subtle)] p-3 font-mono text-xs leading-relaxed text-[var(--ink-primary)] placeholder:text-[var(--ink-muted)] focus:border-[var(--accent)] focus:outline-none"
                />
              </div>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label className="mb-1 block text-xs font-semibold text-[var(--ink-secondary)]">
                    保存子目录（可选）
                  </label>
                  <input
                    type="text"
                    value={importUrlFolder}
                    onChange={(e) => setImportUrlFolder(e.target.value)}
                    placeholder="留空默认存入 网页剪藏"
                    className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-3 py-2 text-xs text-[var(--ink-primary)] placeholder:text-[var(--ink-muted)] focus:border-[var(--accent)] focus:outline-none"
                  />
                </div>
                <div className="flex items-end pb-1.5">
                  <label className="inline-flex cursor-pointer items-center gap-2 text-xs text-[var(--ink-secondary)]">
                    <input
                      type="checkbox"
                      checked={importUrlOverwrite}
                      onChange={(e) => setImportUrlOverwrite(e.target.checked)}
                      className="rounded border-[var(--border-strong)]"
                    />
                    若链接已入库则重新抓取覆盖
                  </label>
                </div>
              </div>
              {importUrlResult && (
                <div className="space-y-2 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-3 text-xs">
                  <div className="flex items-center justify-between font-semibold text-[var(--ink-primary)]">
                    <span>
                      入库 {importUrlResult.imported_count} · 去重跳过 {importUrlResult.skipped_count} · 失败{" "}
                      {importUrlResult.error_count}
                    </span>
                    <span className="font-mono text-[11px] font-normal text-[var(--ink-muted)]">
                      目录：{importUrlResult.target_folder}
                    </span>
                  </div>
                  <div className="max-h-40 space-y-1.5 overflow-y-auto">
                    {importUrlResult.items.map((item, idx) => (
                      <div
                        key={`${item.url}-${idx}`}
                        className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-2.5 py-1.5"
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="truncate font-medium text-[var(--ink-primary)]">
                            {item.title || item.url}
                          </span>
                          <span
                            className={`shrink-0 rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                              item.status === "imported"
                                ? "bg-emerald-100 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300"
                                : item.status === "skipped_duplicate"
                                  ? "bg-amber-100 text-amber-700 dark:bg-amber-950/60 dark:text-amber-300"
                                  : "bg-rose-100 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300"
                            }`}
                          >
                            {item.status === "imported" ? "已入库" : item.status === "skipped_duplicate" ? "已去重" : "失败"}
                          </span>
                        </div>
                        <div className="mt-0.5 truncate text-[11px] text-[var(--ink-muted)]">
                          {item.status === "imported"
                            ? `${item.rel_path}（${item.chars ?? 0} 字）`
                            : item.reason || item.error || ""}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              )}
              <div className="flex items-center justify-end gap-2 border-t border-[var(--border-subtle)] pt-3">
                <button
                  type="button"
                  onClick={() => setImportUrlOpen(false)}
                  className="rounded-lg border border-[var(--border-strong)] px-3.5 py-2 text-xs font-semibold text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                >
                  关闭
                </button>
                <button
                  type="submit"
                  disabled={importUrlSubmitting || !importUrlRaw.trim()}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-4 py-2 text-xs font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                >
                  {importUrlSubmitting ? (
                    <>
                      <Loader2 className="h-3.5 w-3.5 animate-spin" /> 抓取入库中...
                    </>
                  ) : (
                    <>
                      <Link2 className="h-3.5 w-3.5" /> 开始抓取入库
                    </>
                  )}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      <FolderPickerModal
        open={pickerOpen}
        title={
          pickerMode === "mount"
            ? "选择要挂载的文件夹（零拷贝只读）"
            : pickerMode === "relink"
              ? relinkMountName
                ? `为挂载点「${relinkMountName}」选择新目录`
                : "选择移动或改名后的原始文档目录"
              : "选择要添加的本地文件夹"
        }
        onClose={() => setPickerOpen(false)}
        onSelect={(p) => {
          if (pickerMode === "mount") {
            void handleMountExternalFolder(p);
          } else if (pickerMode === "relink") {
            void handleRelinkSource(p, relinkMountName);
          } else {
            void inspectSelectedPath(p);
          }
        }}
      />

      {/* Native <dialog> Safe Removal Confirmation */}
      <dialog
        ref={removeDialogRef}
        aria-labelledby="remove-vault-title"
        onClose={() => {
          const dlg = removeDialogRef.current;
          const choice = dlg?.returnValue || "";
          if (dlg) dlg.returnValue = "";
          const target = removeTarget;
          const cleanup = removeCleanupWs;
          setRemoveTarget(null);
          if (choice === "disconnect" && target) {
            void handleDisconnectRemote(target);
          } else if (choice === "confirm" && target) {
            void executeConfirmedRemove(target, cleanup);
          }
        }}
        className="m-auto w-full max-w-md rounded-2xl border border-[var(--border-strong)] bg-[var(--bg-surface)] p-5 text-[var(--ink-primary)] shadow-2xl"
      >
        {removeTarget && (
          <form method="dialog" className="space-y-3">
            <h1 id="remove-vault-title" className="text-[15px] font-bold text-[var(--ink-primary)]">
              移除知识库「{removeTarget.name}」？
            </h1>
            <p className="text-xs leading-relaxed text-[var(--ink-secondary)]">
              {removeTarget.kind === "remote"
                ? "彻底移除会删除本地记录与已保存密钥，并停止自动发现该库（不会影响提供端电脑上的任何数据）；如果只是暂时不用，建议选择断开连接置灰保留，方便随时一键重连。"
                : "绝对不会删除或修改你的原始文档文件夹。"}
            </p>
            {removeTarget.kind === "local" && (
              <div className="rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-3 py-2 font-mono text-[11px] text-[var(--ink-secondary)]">
                <div className="truncate">
                  原目录（完好保留）：{removeTarget.sources_path || removeTarget.path}
                </div>
              </div>
            )}
            {removeTarget.kind === "local" && removeTarget.storage_mode === "managed" && (
              <label className="flex cursor-pointer items-start gap-2 rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] p-2.5 text-xs">
                <input
                  type="checkbox"
                  checked={removeCleanupWs}
                  onChange={(e) => setRemoveCleanupWs(e.target.checked)}
                  className="mt-0.5"
                />
                <span className="leading-relaxed text-[var(--ink-secondary)]">
                  同时清理可重建缓存（<code className="font-mono">史料_md/</code>）；若包含已整理的{" "}
                  <code className="font-mono">知识库/</code> 或{" "}
                  <code className="font-mono">记忆/</code>，将自动安全归档至{" "}
                  <code className="font-mono">.trash/</code> 目录方便恢复
                </span>
              </label>
            )}
            <div className="flex justify-end gap-2 pt-2">
              <button
                type="submit"
                value="cancel"
                autoFocus
                className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3.5 py-1.5 text-xs font-semibold text-[var(--ink-secondary)] hover:bg-[var(--bg-subtle)]"
              >
                取消
              </button>
              {removeTarget.kind === "remote" && !removeTarget.disconnected && !removeTarget.access_revoked && (
                <button
                  type="submit"
                  value="disconnect"
                  className="rounded-lg border border-[var(--accent)]/40 bg-[var(--accent-soft)] px-3.5 py-1.5 text-xs font-semibold text-[var(--accent)] hover:bg-[var(--accent)]/15"
                >
                  仅断开（置灰保留）
                </button>
              )}
              <button
                type="submit"
                value="confirm"
                className="rounded-lg bg-rose-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-rose-700"
              >
                {removeTarget.kind === "remote" ? "彻底移除" : "确认移除"}
              </button>
            </div>
          </form>
        )}
      </dialog>

      {/* Rename Vault ID Modal */}
      {renameTarget && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4 backdrop-blur-xs">
          <div className="w-full max-w-md rounded-2xl border border-[var(--border-strong)] bg-[var(--bg-surface)] p-5 text-[var(--ink-primary)] shadow-2xl">
            <h3 className="text-[14px] font-bold text-[var(--ink-primary)]">
              修改知识库标识 ({renameTarget.oldId})
            </h3>
            <p className="mt-1 text-xs text-[var(--ink-secondary)]">
              修改后会自动同步更新授权配置与已连接的 AI 工具。
            </p>
            <input
              value={renameTarget.newId}
              onChange={(e) => setRenameTarget({ ...renameTarget, newId: e.target.value })}
              className="mt-3 w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-3 py-2 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
            />
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setRenameTarget(null)}
                className="rounded-lg px-3 py-1.5 text-xs font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
              >
                取消
              </button>
              <button
                type="button"
                onClick={() => void handleRename()}
                className="rounded-lg bg-[var(--accent)] px-4 py-1.5 text-xs font-semibold text-white hover:bg-[var(--accent-hover)]"
              >
                确认修改并同步
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
