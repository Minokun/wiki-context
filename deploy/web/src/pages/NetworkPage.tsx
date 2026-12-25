import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  Bot,
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Code2,
  Copy,
  Eye,
  EyeOff,
  Globe,
  KeyRound,
  Link2,
  Loader2,
  Plus,
  RefreshCw,
  ScanSearch,
  Server,
  Smartphone,
  Trash2,
  Unlink,
  Wifi,
  X,
} from "lucide-react";
import { api } from "../api/client";
import { BrandGlyph } from "../components/BrandIcons";
import { copyToClipboard } from "../platform/adapter";
import { buildPairingAgentPrompt, buildTokenAgentPrompt } from "../utils/agentInstallPrompt";
import { formatShanghaiDateTime } from "../utils/time";
import { formatVerifyCode } from "../utils/devicePairing";
import {
  formatClientSyncBadge,
  isHubTopologyEffective,
  summarizePreviewDiff,
} from "../utils/clientTopology";
import { groupRemoteVaultsByHost, type RemoteHostGroup } from "../utils/vaultStatus";
import {
  DEFAULT_FALLBACK_URL,
  getDetectedEndpointCandidates,
  inferEndpointMeta,
  isFakeTunUrl,
  loadSavedCustomShareUrls,
  normalizeShareUrl,
  saveCustomShareUrls,
  type ShareEndpointOption,
} from "../utils/shareUrl";
import {
  buildUserGroupOptions,
  canEditTokenVaults,
  FLEXIBLE_READER_GROUP,
  vaultsForGroupSelection,
} from "../utils/userGroups";
import type {
  ClientInfo,
  ClientMcpTopology,
  DevicePairRequest,
  LanGatewayStatus,
  LlmEgressPolicy,
  LogStatsResponse,
  McpEngineStatus,
  NetworkDiscoveryResponse,
  TokenRecord,
  VaultInfo,
} from "../types";

interface NetworkPageProps {
  lan: LanGatewayStatus | null;
  vaults: VaultInfo[];
  clients: ClientInfo[];
  tokens?: TokenRecord[];
  groupVaults?: Record<string, string[]>;
  gatewayBaseUrl?: string;
  stats: LogStatsResponse | null;
  memoryMcpEnabled?: boolean;
  clientMcpTopology?: ClientMcpTopology;
  mcpEngineStatus?: McpEngineStatus | null;
  focusPairSignal?: number;
  pairRequests?: DevicePairRequest[];
  onOpenPairModal?: (requestId?: string) => void;
  onRefresh: () => void;
  onToast: (kind: "success" | "error" | "info", msg: string) => void;
}

export const NetworkPage: React.FC<NetworkPageProps> = ({
  lan,
  vaults,
  clients,
  tokens = [],
  groupVaults = {},
  gatewayBaseUrl = "",
  stats,
  memoryMcpEnabled = false,
  clientMcpTopology = "legacy",
  mcpEngineStatus = null,
  focusPairSignal = 0,
  pairRequests = [],
  onOpenPairModal,
  onRefresh,
  onToast,
}) => {
  const [discovery, setDiscovery] = useState<NetworkDiscoveryResponse | null>(null);
  const [scanning, setScanning] = useState(false);

  // Share to another computer: unified token-first flow (pairing code & AI prompts all bind to one token)
  const localVaults = vaults.filter((v) => v.kind === "local");
  const [selectedShareTokenId, setSelectedShareTokenId] = useState<string>("");
  const [showCreateToken, setShowCreateToken] = useState<boolean>(false);
  const [newTokenLabel, setNewTokenLabel] = useState<string>("");
  const [newTokenUid, setNewTokenUid] = useState<string>("");
  const [newTokenAllowAll, setNewTokenAllowAll] = useState<boolean>(true);
  const [newTokenVaults, setNewTokenVaults] = useState<string[]>([]);
  const [newTokenGroups, setNewTokenGroups] = useState<string[]>(["reader"]);
  const [newTokenLlmEgress, setNewTokenLlmEgress] = useState<LlmEgressPolicy>("allow");
  const [creatingToken, setCreatingToken] = useState<boolean>(false);
  const [customShareUrls, setCustomShareUrls] = useState<string[]>(() => loadSavedCustomShareUrls());
  const [customUrlInput, setCustomUrlInput] = useState("");
  const [disabledEndpointUrls, setDisabledEndpointUrls] = useState<string[]>([]);
  const [revealedTokenSecret, setRevealedTokenSecret] = useState<{
    tokenId: string;
    token: string;
  } | null>(null);
  const [revealingToken, setRevealingToken] = useState(false);
  const [copiedExistingPrompt, setCopiedExistingPrompt] = useState(false);

  // OTP Pairing ticket state (always bound to selectedShareTokenId)
  const [generatingCode, setGeneratingCode] = useState(false);
  const [generatedCode, setGeneratedCode] = useState<{
    code: string;
    expires_at: number;
    urls: string[];
    vaultIds: string[];
    forAgent: boolean;
    tokenId: string;
    tokenLabel: string;
  } | null>(null);
  const [copiedAgentPrompt, setCopiedAgentPrompt] = useState(false);
  const [remainSec, setRemainSec] = useState<number>(0);
  const [copiedCode, setCopiedCode] = useState(false);
  const copyCodeTimerRef = useRef<number | null>(null);

  // OTP Pairing consumer (Client side)
  const [inputCode, setInputCode] = useState("");
  const [pairingBusy, setPairingBusy] = useState(false);

  // Manual fallback
  const [showManual, setShowManual] = useState(false);
  const [manualUrl, setManualUrl] = useState("");
  const [manualToken, setManualToken] = useState("");

  // Connected remote wiki-context management
  const activeVaults = useMemo(
    () => vaults.filter((v) => !(v.kind === "remote" && (v.disconnected || v.access_revoked))),
    [vaults],
  );
  const remoteVaults = useMemo(() => vaults.filter((v) => v.kind === "remote"), [vaults]);
  const remoteHostGroups = useMemo(() => groupRemoteVaultsByHost(remoteVaults), [remoteVaults]);
  const [hostBatchBusy, setHostBatchBusy] = useState<
    Record<string, "disconnect" | "reconnect" | "">
  >({});
  const disconnectedRemoteCount = useMemo(
    () => remoteVaults.filter((v) => Boolean(v.disconnected)).length,
    [remoteVaults],
  );
  const revokedRemoteCount = useMemo(
    () => remoteVaults.filter((v) => !v.disconnected && Boolean(v.access_revoked)).length,
    [remoteVaults],
  );
  const [editingRemoteId, setEditingRemoteId] = useState<string | null>(null);
  const [editRemoteUrl, setEditRemoteUrl] = useState("");
  const [editRemoteToken, setEditRemoteToken] = useState("");
  const [editRemoteShowToken, setEditRemoteShowToken] = useState(false);
  const [editRemoteSyncClients, setEditRemoteSyncClients] = useState(true);
  const [remoteBusy, setRemoteBusy] = useState<
    Record<string, "test" | "update" | "disconnect" | "reconnect" | "remove" | "">
  >({});
  const [confirmDisconnectId, setConfirmDisconnectId] = useState<string | null>(null);
  const [confirmRemoveId, setConfirmRemoveId] = useState<string | null>(null);

  // AI Clients Auto-Discovery & Sync state
  const [selectedClients, setSelectedClients] = useState<string[]>([]);
  const [selectedSyncVaults, setSelectedSyncVaults] = useState<string[]>([]);
  const [includeMemory, setIncludeMemory] = useState<boolean>(memoryMcpEnabled);
  const [mcpTopology, setMcpTopology] = useState<ClientMcpTopology>(clientMcpTopology);
  const [syncMode, setSyncMode] = useState<"auto" | "stdio" | "http" | "bridge">("auto");
  const [showUnconnectedInstalled, setShowUnconnectedInstalled] = useState(true);
  const [showNotInstalled, setShowNotInstalled] = useState(false);
  const [scanningAgents, setScanningAgents] = useState(false);
  const [busyClientId, setBusyClientId] = useState<string | null>(null);
  const [previewSnippet, setPreviewSnippet] = useState<{
    cid: string;
    name: string;
    configPath: string;
    text: string;
    topology: ClientMcpTopology;
    willAdd: string[];
    willKeep: string[];
    willRemove: string[];
  } | null>(null);
  const previewCidRef = useRef<string | null>(null);
  const hubEffective = isHubTopologyEffective(mcpTopology, syncMode);
  const [copiedSnippet, setCopiedSnippet] = useState(false);
  const [syncingClients, setSyncingClients] = useState(false);
  const [reloadingStale, setReloadingStale] = useState(false);
  const [showToolDetail, setShowToolDetail] = useState(false);
  const didInitSelection = useRef(false);

  const connectedClients = useMemo(
    () =>
      clients
        .filter((c) => Object.keys(c.configured_servers || {}).length > 0)
        .sort((a, b) => {
          const aRank = a.sync_status === "synced" ? 0 : 1;
          const bRank = b.sync_status === "synced" ? 0 : 1;
          return aRank - bRank;
        }),
    [clients],
  );
  const installedUnconnected = useMemo(
    () =>
      clients.filter(
        (c) => c.installed && Object.keys(c.configured_servers || {}).length === 0,
      ),
    [clients],
  );
  const notInstalledClients = useMemo(
    () =>
      clients.filter(
        (c) => !c.installed && Object.keys(c.configured_servers || {}).length === 0,
      ),
    [clients],
  );

  useEffect(() => {
    setIncludeMemory(memoryMcpEnabled);
  }, [memoryMcpEnabled]);

  useEffect(() => {
    setMcpTopology(clientMcpTopology);
  }, [clientMcpTopology]);

  useEffect(() => {
    previewCidRef.current = previewSnippet?.cid ?? null;
  }, [previewSnippet?.cid]);

  useEffect(() => {
    const cid = previewCidRef.current;
    if (!cid) return;
    const targetClient = clients.find((item) => item.id === cid);
    if (!targetClient) return;
    let cancelled = false;
    void api
      .previewClient({
        client_id: cid,
        mode: syncMode,
        vault_ids: selectedSyncVaults,
        include_memory: includeMemory,
        topology: mcpTopology,
        remove_unlisted_wctx: true,
      })
      .then((res) => {
        if (cancelled) return;
        setPreviewSnippet({
          cid,
          name: shortClientName(targetClient),
          configPath: res.config_path || targetClient.config_path,
          text: res.snippet,
          topology: res.topology || mcpTopology,
          willAdd: res.will_add || [],
          willKeep: res.will_keep || [],
          willRemove: res.will_remove || [],
        });
      })
      .catch(() => {
        // Keep last preview visible if background refresh fails
      });
    return () => {
      cancelled = true;
    };
  }, [mcpTopology, includeMemory, syncMode, selectedSyncVaults]);

  useEffect(() => {
    const activeIds = new Set(activeVaults.map((v) => v.id));
    if (localVaults.length > 0 && newTokenVaults.length === 0) {
      setNewTokenVaults(localVaults.map((v) => v.id));
    }
    setSelectedSyncVaults((prev) => {
      const cleaned = prev.filter((id) => activeIds.has(id));
      if (cleaned.length > 0) {
        return cleaned.length === prev.length ? prev : cleaned;
      }
      return activeVaults.map((v) => v.id);
    });
  }, [vaults, activeVaults]);

  useEffect(() => {
    if (clients.length > 0 && !didInitSelection.current) {
      didInitSelection.current = true;
      setSelectedClients(
        connectedClients.length > 0
          ? connectedClients.map((c) => c.id)
          : installedUnconnected.map((c) => c.id),
      );
    }
  }, [clients, connectedClients, installedUnconnected]);

  // Countdown tick for generated OTP pairing code
  useEffect(() => {
    if (!generatedCode) {
      setRemainSec(0);
      return;
    }
    const update = () => {
      const left = Math.max(0, Math.floor(generatedCode.expires_at - Date.now() / 1000));
      setRemainSec(left);
    };
    update();
    const t = setInterval(update, 1000);
    return () => clearInterval(t);
  }, [generatedCode]);

  useEffect(() => {
    return () => {
      if (copyCodeTimerRef.current !== null) {
        window.clearTimeout(copyCodeTimerRef.current);
      }
    };
  }, []);

  const scanNetwork = async (force = false) => {
    setScanning(true);
    try {
      const res = await api.networkDiscover(force);
      setDiscovery(res);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setScanning(false);
    }
  };

  useEffect(() => {
    void scanNetwork(false);
  }, []);

  useEffect(() => {
    if (focusPairSignal > 0 && localVaults.length > 0 && !generatedCode) {
      const eligible = tokens.find((t) => !t.disabled && !t.expired && t.copyable);
      if (eligible) {
        if (selectedShareTokenId !== eligible.id) {
          setSelectedShareTokenId(eligible.id);
        }
        void handleGenerateCode(false, eligible);
      } else {
        setShowCreateToken(true);
      }
    }
  }, [focusPairSignal]);

  const detectedEndpoints = useMemo(
    () => getDetectedEndpointCandidates(lan, gatewayBaseUrl),
    [lan, gatewayBaseUrl],
  );

  const allEndpointOptions = useMemo<ShareEndpointOption[]>(() => {
    const out: ShareEndpointOption[] = [...detectedEndpoints];
    const seen = new Set(out.map((e) => e.url));
    for (const raw of customShareUrls) {
      const clean = normalizeShareUrl(raw);
      if (!clean || seen.has(clean)) continue;
      seen.add(clean);
      const meta = inferEndpointMeta(clean);
      out.push({ url: clean, kind: "custom", label: meta.label });
    }
    return out;
  }, [detectedEndpoints, customShareUrls]);

  const selectedEndpoints = useMemo(
    () => allEndpointOptions.filter((ep) => !disabledEndpointUrls.includes(ep.url)),
    [allEndpointOptions, disabledEndpointUrls],
  );

  const toggleEndpointUrl = (url: string) => {
    setDisabledEndpointUrls((prev) =>
      prev.includes(url) ? prev.filter((u) => u !== url) : [...prev, url],
    );
  };

  const handleAddCustomShareUrl = () => {
    const clean = normalizeShareUrl(customUrlInput);
    if (!clean) return;
    if (isFakeTunUrl(clean)) {
      onToast("error", "198.18.x.x 是代理虚拟网卡地址，其他电脑无法连通，请填写真实局域网 / Tailscale / 公网地址");
      return;
    }
    const next = Array.from(new Set([...customShareUrls, clean]));
    setCustomShareUrls(next);
    saveCustomShareUrls(next);
    setDisabledEndpointUrls((prev) => prev.filter((u) => u !== clean));
    setCustomUrlInput("");
  };

  const handleRemoveCustomShareUrl = (url: string) => {
    const next = customShareUrls.filter((u) => normalizeShareUrl(u) !== url);
    setCustomShareUrls(next);
    saveCustomShareUrls(next);
    setDisabledEndpointUrls((prev) => prev.filter((u) => u !== url));
  };

  useEffect(() => {
    if (tokens.length === 0) {
      if (selectedShareTokenId) setSelectedShareTokenId("");
      setGeneratedCode(null);
      setRevealedTokenSecret(null);
      setShowCreateToken(true);
      return;
    }
    const stillExists = tokens.some((t) => t.id === selectedShareTokenId);
    if (!stillExists) {
      const preferred =
        tokens.find((t) => !t.disabled && !t.expired && t.copyable) ||
        tokens.find((t) => !t.disabled && !t.expired) ||
        tokens[0];
      setSelectedShareTokenId(preferred?.id || "");
      setGeneratedCode(null);
      setRevealedTokenSecret(null);
    }
  }, [tokens, selectedShareTokenId]);

  const selectedShareToken = useMemo(
    () => tokens.find((t) => t.id === selectedShareTokenId) || null,
    [tokens, selectedShareTokenId],
  );

  const selectedShareTokenEligible = Boolean(
    selectedShareToken &&
      !selectedShareToken.disabled &&
      !selectedShareToken.expired &&
      selectedShareToken.copyable,
  );

  const handleSelectShareToken = (nextId: string) => {
    setSelectedShareTokenId(nextId);
    setCopiedExistingPrompt(false);
    setCopiedAgentPrompt(false);
    setCopiedCode(false);
    setGeneratedCode(null);
    setRevealedTokenSecret(null);
  };

  const handleCreateAndSelectToken = async () => {
    const cleanLabel = newTokenLabel.trim();
    const rawUid = newTokenUid.trim() || cleanLabel;
    const slugUid =
      rawUid
        .replace(/[^\w\u4e00-\u9fff.@:-]+/g, "-")
        .replace(/^-+|-+$/g, "") || `user-${Date.now().toString(36).slice(-4)}`;
    const allowedVaults = newTokenVaultsEditable
      ? (newTokenAllowAll ? ["*"] : newTokenVaults)
      : vaultsForGroupSelection(selectedNewTokenGroup, groupVaults);
    if (allowedVaults.length === 0) {
      onToast("error", "请至少选择一个授权知识库");
      return;
    }
    setCreatingToken(true);
    try {
      const res = await api.createToken({
        uid: slugUid,
        label: cleanLabel || slugUid,
        groups: [selectedNewTokenGroup],
        allowed_vaults: allowedVaults,
        llm_egress_policy: newTokenLlmEgress,
      });
      setSelectedShareTokenId(res.record.id);
      setRevealedTokenSecret({ tokenId: res.record.id, token: res.token });
      setGeneratedCode(null);
      setCopiedExistingPrompt(false);
      setCopiedAgentPrompt(false);
      setCopiedCode(false);
      setNewTokenLabel("");
      setNewTokenUid("");
      setNewTokenAllowAll(true);
      setShowCreateToken(false);
      onToast(
        "success",
        `已创建并选用令牌「${res.record.label || res.record.uid}」（${allowedVaults.includes("*") ? "全部知识库" : allowedVaults.join(", ")}）`,
      );
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setCreatingToken(false);
    }
  };

  const existingTokenPrompt = useMemo(() => {
    if (!selectedShareToken || !revealedTokenSecret || revealedTokenSecret.tokenId !== selectedShareToken.id) {
      return "";
    }
    const allowAll = (selectedShareToken.allowed_vaults || ["*"]).includes("*");
    const matched = allowAll
      ? localVaults
      : localVaults.filter((v) => (selectedShareToken.allowed_vaults || []).includes(v.id));
    const vs = (
      matched.length > 0
        ? matched
        : (selectedShareToken.allowed_vaults || [])
            .filter((x) => x !== "*")
            .map((id) => ({ id, name: id }))
    ).map((v) => ({ id: v.id, name: v.name || v.id }));
    const pendingCustom = normalizeShareUrl(customUrlInput);
    const promptEndpoints =
      selectedEndpoints.length > 0
        ? selectedEndpoints.map((e) => ({ url: e.url, label: e.label }))
        : pendingCustom && !isFakeTunUrl(pendingCustom)
          ? [{ url: pendingCustom, label: inferEndpointMeta(pendingCustom).label }]
          : DEFAULT_FALLBACK_URL;
    return buildTokenAgentPrompt(promptEndpoints, revealedTokenSecret.token, vs, DEFAULT_FALLBACK_URL);
  }, [selectedShareToken, revealedTokenSecret, localVaults, selectedEndpoints, customUrlInput]);

  const handleGenerateExistingTokenPrompt = async () => {
    if (!selectedShareToken) return;
    if (selectedShareToken.disabled) {
      onToast("error", "该令牌已被禁用，请先在「共享权限」启用后再生成");
      return;
    }
    if (selectedShareToken.expired) {
      onToast("error", "该令牌已过期，请先在「共享权限」延长有效期后再生成");
      return;
    }
    if (!selectedShareToken.copyable) {
      onToast("info", "该密钥创建于旧版本未保存原文，请先到「共享权限」点「重置密钥」");
      return;
    }
    setRevealingToken(true);
    setCopiedExistingPrompt(false);
    try {
      const res = await api.revealToken(selectedShareToken.id);
      setRevealedTokenSecret({ tokenId: selectedShareToken.id, token: res.token });
      onToast("success", `已基于令牌「${selectedShareToken.label || selectedShareToken.uid}」生成 AI 安装指令`);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setRevealingToken(false);
    }
  };

  const agentPrompt = useMemo(() => {
    if (!generatedCode) return "";
    let host = "";
    try {
      const b64 = generatedCode.code.slice("wctx1_".length).replace(/-/g, "+").replace(/_/g, "/");
      const padded = b64 + "=".repeat((4 - (b64.length % 4)) % 4);
      const bytes = Uint8Array.from(atob(padded), (c) => c.charCodeAt(0));
      host = String(JSON.parse(new TextDecoder().decode(bytes))?.host || "");
    } catch {
      host = "";
    }
    const allowAll = generatedCode.vaultIds.includes("*");
    const vs = (allowAll ? localVaults : localVaults.filter((v) => generatedCode.vaultIds.includes(v.id))).map(
      (v) => ({ id: v.id, name: v.name || v.id }),
    );
    return buildPairingAgentPrompt(generatedCode.code, generatedCode.expires_at, host, vs);
  }, [generatedCode, localVaults]);

  const toggleGateway = async () => {
    try {
      if (lan?.running) {
        await api.lanGatewayStop();
        onToast("info", "已关闭局域网共享");
      } else {
        await api.lanGatewayStart(lan?.port || 8090);
        onToast("success", "局域网共享已开启（未授权设备无法访问）");
      }
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleGenerateCode = async (forAgent = false, targetTokenOverride?: TokenRecord) => {
    const targetTok = targetTokenOverride || selectedShareToken;
    if (!targetTok) {
      setShowCreateToken(true);
      onToast("info", "请先选择或新建一个访问令牌，再生成配对码或 AI 安装指令");
      return;
    }
    if (targetTok.disabled) {
      onToast("error", "该令牌已被禁用，请先在「共享权限」启用后再生成");
      return;
    }
    if (targetTok.expired) {
      onToast("error", "该令牌已过期，请先在「共享权限」延长有效期后再生成");
      return;
    }
    if (!targetTok.copyable) {
      onToast("info", "该密钥创建于旧版本未保存原文，请先到「共享权限」点「重置密钥」，或新建令牌");
      return;
    }
    setGeneratingCode(true);
    try {
      const res = await api.createPairingCode({
        token_id: targetTok.id,
        // AI agents need time to install wctx before redeeming; the code stays single-use.
        ttl_sec: forAgent ? 900 : 300,
      });
      const tokVaults = res.allowed_vaults || targetTok.allowed_vaults || ["*"];
      setCopiedAgentPrompt(false);
      setCopiedCode(false);
      setGeneratedCode({
        code: res.code,
        expires_at: res.expires_at,
        urls: res.urls,
        vaultIds: tokVaults,
        forAgent,
        tokenId: targetTok.id,
        tokenLabel: res.token_label || targetTok.label || targetTok.uid,
      });
      onToast(
        "success",
        forAgent
          ? `已基于令牌「${res.token_label || targetTok.label || targetTok.uid}」生成 15 分钟有效的 AI 安装指令（不产生重复令牌）`
          : `已基于令牌「${res.token_label || targetTok.label || targetTok.uid}」生成 5 分钟有效的一次性配对码`,
      );
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setGeneratingCode(false);
    }
  };

  const handleConnectCode = async () => {
    if (!inputCode.trim()) return;
    setPairingBusy(true);
    try {
      const res = await api.connectWithPairingCode({
        code: inputCode.trim(),
        sync_clients: true,
      });
      onToast(
        "success",
        `已连接 ${res.paired_host}（${res.latency_ms}ms），接入 ${res.connected_vaults.length} 个共享知识库并已同步到 AI 工具`,
      );
      setInputCode("");
      onRefresh();
      void scanNetwork(false);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setPairingBusy(false);
    }
  };

  const handleManualConnect = async () => {
    if (!manualUrl.trim() || !manualToken.trim()) return;
    try {
      await api.connectRemote({
        gateway_url: manualUrl.trim(),
        token: manualToken.trim(),
        sync_clients: true,
      });
      onToast("success", "已连接共享电脑并同步到本机 AI 工具");
      setManualToken("");
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const startEditRemote = (v: VaultInfo) => {
    if (editingRemoteId === v.id) {
      setEditingRemoteId(null);
      setEditRemoteToken("");
      return;
    }
    setEditingRemoteId(v.id);
    setEditRemoteUrl(v.gateway_url || "");
    setEditRemoteToken("");
    setEditRemoteShowToken(false);
    setEditRemoteSyncClients(true);
    setConfirmDisconnectId(null);
    setConfirmRemoveId(null);
  };

  const handleTestRemote = async (v: VaultInfo) => {
    setRemoteBusy((prev) => ({ ...prev, [v.id]: "test" }));
    try {
      const res = await api.testRemote(v.id);
      if (res.ok) {
        onToast(
          "success",
          `「${v.name}」连接正常（${res.uid || v.remote_uid || "ok"} · ${res.latency_ms}ms · ${res.docs ?? v.docs} 篇文档）`,
        );
      } else {
        onToast("error", `「${v.name}」连接异常：${res.error || "认证失败"}`);
      }
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setRemoteBusy((prev) => ({ ...prev, [v.id]: "" }));
    }
  };

  const handleUpdateRemote = async (v: VaultInfo) => {
    const nextUrl = editRemoteUrl.trim();
    const nextTok = editRemoteToken.trim();
    if (!nextUrl && !nextTok) {
      onToast("info", "请填写新的访问密钥或网关地址");
      return;
    }
    setRemoteBusy((prev) => ({ ...prev, [v.id]: "update" }));
    try {
      const res = await api.updateRemote({
        vault_id: v.id,
        gateway_url: nextUrl || undefined,
        token: nextTok || undefined,
        sync_clients: editRemoteSyncClients,
      });
      setEditRemoteToken("");
      setEditingRemoteId(null);
      onToast(
        "success",
        `已更新「${v.name}」（${res.uid} · ${res.token_masked}）${editRemoteSyncClients ? "，并同步至已安装 AI 工具" : ""}`,
      );
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setRemoteBusy((prev) => ({ ...prev, [v.id]: "" }));
    }
  };

  const handleDisconnectRemote = async (v: VaultInfo) => {
    setRemoteBusy((prev) => ({ ...prev, [v.id]: "disconnect" }));
    try {
      await api.disconnectRemote({ vault_id: v.id, sync_clients: true });
      setConfirmDisconnectId(null);
      if (editingRemoteId === v.id) {
        setEditingRemoteId(null);
      }
      onToast("info", `已断开远程共享库「${v.name}」，状态已置灰，可随时一键重连`);
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setRemoteBusy((prev) => ({ ...prev, [v.id]: "" }));
    }
  };

  const handleReconnectRemote = async (v: VaultInfo) => {
    setRemoteBusy((prev) => ({ ...prev, [v.id]: "reconnect" }));
    try {
      const res = await api.reconnectRemote({ vault_id: v.id, sync_clients: true });
      setConfirmDisconnectId(null);
      setConfirmRemoveId(null);
      onToast(
        "success",
        `已重新连接「${v.name}」（${res.uid} · ${res.docs} 篇文档），并已同步本机 AI 工具`,
      );
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setRemoteBusy((prev) => ({ ...prev, [v.id]: "" }));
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
      setConfirmDisconnectId(null);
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
      setConfirmDisconnectId(null);
      setConfirmRemoveId(null);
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

  const handleRemoveRemote = async (v: VaultInfo) => {
    setRemoteBusy((prev) => ({ ...prev, [v.id]: "remove" }));
    try {
      await api.removeVault(v.id, false);
      setConfirmRemoveId(null);
      if (editingRemoteId === v.id) {
        setEditingRemoteId(null);
      }
      onToast("info", `已彻底移除远程共享库「${v.name}」`);
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setRemoteBusy((prev) => ({ ...prev, [v.id]: "" }));
    }
  };

  const shortClientName = (c: ClientInfo): string =>
    c.id === "dsh" ? "DSH" : c.name.replace(/\s*\(.*\)$/, "");

  const handlePreviewClient = async (c: ClientInfo) => {
    try {
      const res = await api.previewClient({
        client_id: c.id,
        mode: syncMode,
        vault_ids: selectedSyncVaults,
        include_memory: includeMemory,
        topology: mcpTopology,
        remove_unlisted_wctx: true,
      });
      setCopiedSnippet(false);
      setPreviewSnippet({
        cid: c.id,
        name: shortClientName(c),
        configPath: res.config_path || c.config_path,
        text: res.snippet,
        topology: res.topology || mcpTopology,
        willAdd: res.will_add || [],
        willKeep: res.will_keep || [],
        willRemove: res.will_remove || [],
      });
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  const handleScanAgents = async () => {
    setScanningAgents(true);
    try {
      const res = await api.scanClients();
      const connectedNow = res.clients.filter(
        (c) => Object.keys(c.configured_servers || {}).length > 0,
      ).length;
      const unconnNow = res.clients.filter(
        (c) => c.installed && Object.keys(c.configured_servers || {}).length === 0,
      ).length;
      onToast(
        "success",
        `扫描完成：已连接 ${connectedNow} 款，本机另检测到 ${unconnNow} 款已安装工具`,
      );
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setScanningAgents(false);
    }
  };

  const handleSyncClients = async (targetIds: string[]) => {
    if (targetIds.length === 0) return;
    if (targetIds.length === 1) {
      setBusyClientId(targetIds[0]);
    } else {
      setSyncingClients(true);
    }
    try {
      const res = await api.syncClients({
        client_ids: targetIds,
        mode: syncMode,
        vault_ids: selectedSyncVaults,
        remove_unlisted_wctx: true,
        include_memory: includeMemory,
        topology: mcpTopology,
      });
      onToast("success", `已成功连接 ${res.results.length} 个 AI 工具，重启对应工具即可生效`);
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setSyncingClients(false);
      setBusyClientId(null);
    }
  };

  const handleDisconnectClient = async (c: ClientInfo) => {
    setBusyClientId(c.id);
    try {
      await api.disconnectClients([c.id]);
      setSelectedClients((prev) => prev.filter((x) => x !== c.id));
      onToast("info", `已移除「${shortClientName(c)}」中的知识库连接（原有其他配置已保留）`);
      onRefresh();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusyClientId(null);
    }
  };

  const renderCompactClientRow = (c: ClientInfo, actionLabel: string) => {
    const checked = selectedClients.includes(c.id);
    const isBusy = busyClientId === c.id;
    return (
      <div
        key={c.id}
        title={c.config_path}
        className={`flex items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs transition ${
          checked
            ? "border-[var(--accent)]/45 bg-[var(--accent-soft)]/50"
            : "border-[var(--border-default)] bg-[var(--bg-subtle)]"
        }`}
      >
        <label className="flex min-w-0 cursor-pointer items-center gap-2">
          <input
            type="checkbox"
            checked={checked}
            onChange={() =>
              setSelectedClients((prev) =>
                checked ? prev.filter((x) => x !== c.id) : [...prev, c.id],
              )
            }
          />
          <BrandGlyph brand={c.id} className="h-3.5 w-3.5" />
          <span className="truncate font-semibold text-[var(--ink-primary)]">
            {shortClientName(c)}
          </span>
          {(c.other_mcp_count || 0) > 0 && (
            <span className="shrink-0 text-[11px] text-[var(--ink-muted)]">
              (保留原有 {c.other_mcp_count} 个)
            </span>
          )}
        </label>
        <div className="flex shrink-0 items-center gap-2">
          <button
            type="button"
            onClick={() => void handlePreviewClient(c)}
            className="text-[11px] font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
          >
            查看
          </button>
          <button
            type="button"
            disabled={isBusy}
            onClick={() => void handleSyncClients([c.id])}
            className="rounded-md border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-0.5 text-[11px] font-semibold text-[var(--accent)] hover:bg-[var(--accent-soft)] disabled:opacity-40"
          >
            {isBusy ? "处理中..." : actionLabel}
          </button>
        </div>
      </div>
    );
  };

  const groupOptions = useMemo(() => buildUserGroupOptions(groupVaults), [groupVaults]);
  const selectedNewTokenGroup =
    newTokenGroups.find((g) => groupOptions.some((o) => o.id === g)) || FLEXIBLE_READER_GROUP;
  const newTokenVaultsEditable = canEditTokenVaults(selectedNewTokenGroup);

  const maxClientCalls = Math.max(1, ...(stats?.by_client || []).map((x) => x.count));
  const fmtCountdown = `${String(Math.floor(remainSec / 60)).padStart(2, "0")}:${String(
    remainSec % 60,
  ).padStart(2, "0")}`;

  return (
    <div className="flex min-w-0 flex-1 flex-col overflow-hidden lg:flex-row">
      {/* Center Stage */}
      <main className="flex min-w-0 flex-1 flex-col overflow-y-auto bg-[var(--bg-surface)]">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--border-default)] px-5 py-3.5">
          <div>
            <h1 className="text-[15px] font-bold text-[var(--ink-primary)]">
              设备连接与 AI 工具
            </h1>
            <p className="text-xs text-[var(--ink-muted)]">
              一键连接本机已安装的 AI 工具，或通过一次性配对码把知识库共享给其他电脑
            </p>
          </div>
          <button
            type="button"
            onClick={() => void toggleGateway()}
            className={`inline-flex items-center gap-1.5 rounded-lg px-3.5 py-1.5 text-xs font-semibold transition ${
              lan?.running
                ? "border border-rose-300 bg-rose-50 text-rose-800 hover:bg-rose-100 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300"
                : "bg-emerald-600 text-white hover:bg-emerald-700"
            }`}
          >
            <Wifi className="h-3.5 w-3.5" />
            {lan?.running ? `关闭局域网共享 (:${lan.port})` : "开启局域网共享"}
          </button>
        </div>

        <div className="space-y-6 p-5">
          {/* LAN Gateway Active Banner / Port Conflict */}
          {lan?.port_conflict && (
            <div className="flex items-center gap-2 rounded-xl border border-amber-300 bg-amber-50 px-4 py-2.5 text-xs text-amber-900 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-300">
              <AlertTriangle className="h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
              <span>{lan.port_conflict}</span>
            </div>
          )}

          {lan?.running && (
            <div className="flex flex-wrap items-center gap-2 rounded-xl border border-emerald-200 bg-emerald-50/70 px-4 py-2.5 text-xs dark:border-emerald-800 dark:bg-emerald-950/35">
              <span className="h-2 w-2 rounded-full bg-emerald-500" />
              <span className="font-semibold text-emerald-950 dark:text-emerald-200">
                局域网共享已开启：
              </span>
              {(lan.lan_urls || []).map((u) => (
                <span
                  key={u}
                  className="rounded-md border border-emerald-200 bg-[var(--bg-surface)] px-2 py-0.5 font-mono text-emerald-900 dark:border-emerald-800 dark:text-emerald-300"
                >
                  {u}
                </span>
              ))}
              {discovery?.tailscale.self_ips.map((ip) => (
                <span
                  key={ip}
                  className="rounded-md border border-[var(--accent)]/30 bg-[var(--accent-soft)] px-2 py-0.5 font-mono text-[var(--accent)]"
                >
                  Tailscale http://{ip}:{lan.port}
                </span>
              ))}
            </div>
          )}

          {pairRequests.length > 0 && (
            <section className="space-y-2.5 rounded-xl border border-amber-300 bg-amber-50/75 p-4 text-xs dark:border-amber-700/80 dark:bg-amber-950/35">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-[13px] font-bold text-amber-950 dark:text-amber-200">
                  <span className="h-2 w-2 animate-pulse rounded-full bg-amber-500" />
                  待审批的局域网设备配对请求（{pairRequests.length}）
                </div>
                <span className="text-[11px] text-amber-800 dark:text-amber-300">
                  请核对设备屏幕上的 6 位验证码后授权连接
                </span>
              </div>
              <div className="space-y-2">
                {pairRequests.map((req) => (
                  <div
                    key={req.request_id}
                    className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-amber-200 bg-[var(--bg-surface)] px-3.5 py-2.5 dark:border-amber-800/70"
                  >
                    <div className="flex min-w-0 flex-wrap items-center gap-2.5">
                      <Smartphone className="h-4 w-4 shrink-0 text-[var(--accent)]" />
                      <span className="font-semibold text-[var(--ink-primary)]">
                        {req.device_name || req.device_id}
                      </span>
                      <span className="font-mono text-[11px] text-[var(--ink-muted)]">
                        {req.client_ip}
                      </span>
                      <span className="rounded-md bg-[var(--accent-soft)] px-2 py-0.5 font-mono text-xs font-bold tracking-widest text-[var(--accent)] tabular-nums">
                        {formatVerifyCode(req.verify_code)}
                      </span>
                      <span className="inline-flex items-center gap-1 font-mono text-[11px] text-[var(--ink-muted)] tabular-nums">
                        <Clock className="h-3 w-3" />
                        {Math.max(0, Math.floor(req.expires_in))}s 后过期
                      </span>
                    </div>
                    <button
                      type="button"
                      onClick={() => onOpenPairModal?.(req.request_id)}
                      className="rounded-lg bg-[var(--accent)] px-3 py-1.5 text-xs font-semibold text-white hover:bg-[var(--accent-hover)]"
                    >
                      核对并授权
                    </button>
                  </div>
                ))}
              </div>
            </section>
          )}

          {/* Section 1 (Primary): Local AI Tools (Connected + Installed) */}
          <section className="space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h2 className="text-[14px] font-bold text-[var(--ink-primary)]">本机 AI 工具</h2>
                <p className="text-xs text-[var(--ink-muted)]">
                  已连接 {connectedClients.length} 款 · 本机另检测到 {installedUnconnected.length}{" "}
                  款未连接（自动保留原有配置）
                </p>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  disabled={scanningAgents}
                  onClick={() => void handleScanAgents()}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs font-semibold text-[var(--ink-primary)] hover:bg-[var(--bg-subtle)] disabled:opacity-50"
                >
                  <ScanSearch
                    className={`h-3.5 w-3.5 text-[var(--accent)] ${scanningAgents ? "animate-pulse" : ""}`}
                  />
                  {scanningAgents ? "扫描中..." : "重新扫描"}
                </button>
                <select
                  value={syncMode}
                  onChange={(e) =>
                    setSyncMode(e.target.value as "auto" | "stdio" | "http" | "bridge")
                  }
                  className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs font-medium text-[var(--ink-primary)]"
                >
                  <option value="auto">自动选择（推荐）</option>
                  <option value="stdio">仅本地直连</option>
                  <option value="http">仅局域网地址</option>
                  <option value="bridge">兼容桥接模式</option>
                </select>
                <button
                  type="button"
                  disabled={syncingClients || selectedClients.length === 0}
                  onClick={() => void handleSyncClients(selectedClients)}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-40"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${syncingClients ? "animate-spin" : ""}`} />
                  一键同步所选 ({selectedClients.length})
                </button>
              </div>
            </div>

            {/* Upgrade / Stale MCP Process Banner */}
            {mcpEngineStatus && (mcpEngineStatus.needs_client_reload || mcpEngineStatus.stale_process_count > 0) && (
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-300 bg-amber-50/90 px-3.5 py-2.5 text-xs dark:border-amber-800 dark:bg-amber-950/35">
                <div className="flex items-center gap-2 text-amber-950 dark:text-amber-200">
                  <AlertTriangle className="h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
                  <span>
                    {mcpEngineStatus.stale_process_count > 0
                      ? `检测到 ${mcpEngineStatus.stale_process_count} 个在旧版引擎下启动的常驻 MCP 进程（当前引擎 v${mcpEngineStatus.engine_version}）。`
                      : `当前引擎已更新至 v${mcpEngineStatus.engine_version}，建议重新同步已连接客户端以启用最新 MCP 能力。`}
                  </span>
                </div>
                <button
                  type="button"
                  disabled={reloadingStale}
                  onClick={async () => {
                    setReloadingStale(true);
                    try {
                      const res = await api.reloadStaleClients();
                      onToast(
                        "success",
                        res.reloaded.length > 0
                          ? `已重载 ${res.reloaded.length} 个客户端配置（支持热重载的客户端将自动重启新进程）`
                          : "已记录最新版本状态；非热重载客户端请重启应用使进程生效",
                      );
                      onRefresh();
                    } catch (e) {
                      onToast("error", e instanceof Error ? e.message : String(e));
                    } finally {
                      setReloadingStale(false);
                    }
                  }}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-amber-600 px-3 py-1 font-semibold text-white hover:bg-amber-700 disabled:opacity-50"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${reloadingStale ? "animate-spin" : ""}`} />
                  {reloadingStale ? "重载中..." : "一键重载客户端 MCP"}
                </button>
              </div>
            )}

            {/* MCP Access Topology Toggle (Unified Hub vs Legacy Per-Vault) */}
            <div className="flex flex-col gap-2 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-3 text-xs sm:flex-row sm:items-center sm:justify-between">
              <div className="space-y-0.5">
                <div className="font-semibold text-[var(--ink-primary)]">MCP 接入拓扑</div>
                <div className="text-[11px] text-[var(--ink-muted)]">
                  {mcpTopology === "hub"
                    ? "仅写入 wiki-kb（7 个只读工具）+ wiki-memory，多库上下文恒定不膨胀"
                    : "每个知识库单独挂载 1 个 MCP 服务（随时可切换回滚）"}
                </div>
                {mcpTopology === "hub" && !hubEffective && (
                  <div className="text-[11px] text-amber-700 dark:text-amber-300">
                    当前为纯远程 / 桥接模式，将直接同步所选知识库，不写入 wiki-kb。
                  </div>
                )}
              </div>
              <div className="inline-flex shrink-0 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] p-0.5">
                <button
                  type="button"
                  onClick={() => setMcpTopology("hub")}
                  className={`rounded-md px-2.5 py-1 text-[11px] font-semibold transition ${
                    mcpTopology === "hub"
                      ? "bg-[var(--accent)] text-white"
                      : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                  }`}
                >
                  统一入口（双进程 · 推荐）
                </button>
                <button
                  type="button"
                  onClick={() => setMcpTopology("legacy")}
                  className={`rounded-md px-2.5 py-1 text-[11px] font-semibold transition ${
                    mcpTopology === "legacy"
                      ? "bg-[var(--accent)] text-white"
                      : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                  }`}
                >
                  传统逐库
                </button>
              </div>
            </div>

            {/* Vault Selection Pills & Quick Select */}
            <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="font-medium text-[var(--ink-secondary)]">选择要接入的服务：</span>
                <button
                  type="button"
                  onClick={() => setIncludeMemory((v) => !v)}
                  className={`rounded-md border px-2.5 py-0.5 font-semibold ${
                    includeMemory
                      ? "border-emerald-400 bg-emerald-50 text-emerald-800 dark:border-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-200"
                      : "border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-secondary)]"
                  }`}
                >
                  {includeMemory ? "✓ " : ""}个人记忆 (wiki-memory)
                </button>
                {hubEffective ? (
                  <span className="rounded-md border border-[var(--accent)] bg-[var(--accent-soft)] px-2.5 py-0.5 font-semibold text-[var(--accent)]">
                    ✓ 统一知识库中枢 (wiki-kb · 覆盖全部 {activeVaults.length} 个库)
                  </span>
                ) : (
                  activeVaults.map((v) => {
                    const on = selectedSyncVaults.includes(v.id);
                    return (
                      <button
                        key={v.id}
                        type="button"
                        onClick={() =>
                          setSelectedSyncVaults((prev) =>
                            on ? prev.filter((x) => x !== v.id) : [...prev, v.id],
                          )
                        }
                        className={`rounded-md border px-2.5 py-0.5 font-semibold ${
                          on
                            ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                            : "border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-secondary)]"
                        }`}
                      >
                        {v.name}
                      </button>
                    );
                  })
                )}
              </div>
              <div className="flex items-center gap-2 text-[11px]">
                {connectedClients.length > 0 && (
                  <>
                    <button
                      type="button"
                      onClick={() => setSelectedClients(connectedClients.map((c) => c.id))}
                      className="font-medium text-[var(--accent)] hover:underline"
                    >
                      全选已连接
                    </button>
                    <span className="text-[var(--border-strong)]">|</span>
                  </>
                )}
                <button
                  type="button"
                  onClick={() =>
                    setSelectedClients(
                      clients.filter((c) => c.installed).map((c) => c.id),
                    )
                  }
                  className="font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] hover:underline"
                >
                  全选本机已安装
                </button>
                <span className="text-[var(--border-strong)]">|</span>
                <button
                  type="button"
                  onClick={() => setSelectedClients([])}
                  className="font-medium text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
                >
                  清空
                </button>
              </div>
            </div>

            {/* Group 1: Connected Clients */}
            {connectedClients.length > 0 && (
              <div className="space-y-2">
                <div className="text-xs font-semibold text-[var(--ink-secondary)]">
                  已连接 ({connectedClients.length})
                </div>
                <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
                  {connectedClients.map((c) => {
                    const checked = selectedClients.includes(c.id);
                    const hasIssue = c.command_ok === false && (c.command_issues || []).length > 0;
                    const isBusy = busyClientId === c.id;
                    return (
                      <div
                        key={c.id}
                        className={`flex flex-col justify-between rounded-xl border p-3.5 text-xs transition ${
                          checked
                            ? "border-[var(--accent)]/45 bg-[var(--accent-soft)]/50"
                            : "border-[var(--border-default)] bg-[var(--bg-subtle)]"
                        }`}
                      >
                        <div>
                          <div className="flex items-start justify-between gap-2">
                            <label className="flex min-w-0 cursor-pointer items-center gap-2">
                              <input
                                type="checkbox"
                                checked={checked}
                                onChange={() =>
                                  setSelectedClients((prev) =>
                                    checked ? prev.filter((x) => x !== c.id) : [...prev, c.id],
                                  )
                                }
                              />
                              <BrandGlyph brand={c.id} className="h-4 w-4" />
                              <span className="truncate text-[13px] font-bold text-[var(--ink-primary)]">
                                {shortClientName(c)}
                              </span>
                            </label>
                            <span
                              className={`shrink-0 whitespace-nowrap rounded-md px-2 py-0.5 text-xs font-semibold ${
                                c.sync_status === "synced"
                                  ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300"
                                  : "bg-amber-50 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300"
                              }`}
                            >
                              {formatClientSyncBadge(c)}
                            </span>
                          </div>

                          <div
                            className="mt-1.5 truncate font-mono text-[11px] text-[var(--ink-muted)]"
                            title={c.config_path}
                          >
                            {c.config_path}
                          </div>

                          {(c.other_mcp_count || 0) > 0 && (
                            <div className="mt-1 text-[11px] text-[var(--ink-secondary)]">
                              已保留原有 {c.other_mcp_count} 个工具
                            </div>
                          )}

                          {c.triggers_supported && (
                            <div
                              className="mt-1 flex flex-wrap items-center gap-1.5 text-[11px]"
                              title={
                                c.triggers_configured
                                  ? `已启用自动触发：${(c.trigger_items || []).join(", ")}`
                                  : "尚未安装自动触发规则/Hook，点击「更新连接」即可自动启用"
                              }
                            >
                              {c.triggers_configured ? (
                                <span className="inline-flex items-center rounded border border-emerald-200 bg-emerald-50 px-1.5 py-0.5 font-medium text-emerald-700 dark:border-emerald-800 dark:bg-emerald-950/50 dark:text-emerald-300">
                                  自动触发 · {(c.trigger_items || []).join("+")}
                                </span>
                              ) : (
                                <span className="inline-flex items-center rounded border border-[var(--border-default)] bg-[var(--bg-surface)] px-1.5 py-0.5 text-[var(--ink-muted)]">
                                  未启用自动触发（更新连接可启用）
                                </span>
                              )}
                            </div>
                          )}

                          {hasIssue && (
                            <div className="mt-2 rounded-lg border border-amber-300 bg-amber-50 p-2 text-amber-900 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-300">
                              <div className="font-semibold">检测到程序路径变更：</div>
                              <div className="truncate font-mono">{c.command_issues?.join("; ")}</div>
                            </div>
                          )}
                        </div>

                        <div className="mt-3 flex items-center justify-between gap-2 border-t border-[var(--border-subtle)] pt-2">
                          <div className="flex items-center gap-2.5">
                            <button
                              type="button"
                              onClick={() => void handlePreviewClient(c)}
                              className="inline-flex items-center gap-1 font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                            >
                              <Code2 className="h-3.5 w-3.5" /> 查看配置
                            </button>
                            <button
                              type="button"
                              disabled={isBusy}
                              onClick={() => void handleDisconnectClient(c)}
                              className="inline-flex items-center gap-1 font-medium text-rose-600 hover:text-rose-700 disabled:opacity-40 dark:text-rose-400"
                              title="仅移除 wiki-context 配置，保留其他工具"
                            >
                              <Unlink className="h-3 w-3" /> 断开
                            </button>
                          </div>
                          <button
                            type="button"
                            disabled={isBusy}
                            onClick={() => void handleSyncClients([c.id])}
                            className="inline-flex items-center gap-1 rounded-md border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1 font-semibold text-[var(--accent)] hover:bg-[var(--accent-soft)] disabled:opacity-40"
                          >
                            <Check className="h-3 w-3" />
                            {isBusy ? "处理中..." : hasIssue ? "一键修复" : "更新连接"}
                          </button>
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>
            )}

            {/* Group 2: Installed on This Machine (Unconnected, Compact & Collapsible) */}
            {installedUnconnected.length > 0 && (
              <div className="space-y-2">
                <button
                  type="button"
                  onClick={() => setShowUnconnectedInstalled((v) => !v)}
                  className="inline-flex items-center gap-1.5 text-xs font-semibold text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                >
                  {showUnconnectedInstalled ? (
                    <ChevronDown className="h-3.5 w-3.5" />
                  ) : (
                    <ChevronRight className="h-3.5 w-3.5" />
                  )}
                  <span>本机已安装（未连接） ({installedUnconnected.length})</span>
                  {!showUnconnectedInstalled && (
                    <span className="truncate font-normal text-[var(--ink-muted)]">
                      · {installedUnconnected.slice(0, 4).map(shortClientName).join("、")}
                      {installedUnconnected.length > 4 ? " 等" : ""}
                    </span>
                  )}
                </button>
                {showUnconnectedInstalled && (
                  <div className="grid grid-cols-1 gap-2 md:grid-cols-2 xl:grid-cols-3">
                    {installedUnconnected.map((c) => renderCompactClientRow(c, "连接"))}
                  </div>
                )}
              </div>
            )}

            {connectedClients.length === 0 && installedUnconnected.length === 0 && (
              <div className="rounded-xl border border-dashed border-[var(--border-strong)] bg-[var(--bg-subtle)] px-4 py-5 text-center text-xs text-[var(--ink-secondary)]">
                暂未在本机检测到已安装的 AI 工具，可点击右上角「重新扫描」或展开下方兼容列表。
              </div>
            )}

            {/* Group 3: Other Supported Tools Not Installed (Collapsed by Default) */}
            {notInstalledClients.length > 0 && (
              <div className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)]/60">
                <button
                  type="button"
                  onClick={() => setShowNotInstalled((v) => !v)}
                  className="flex w-full items-center justify-between gap-2 px-3.5 py-2 text-left text-xs text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
                >
                  <span className="flex min-w-0 items-center gap-1.5">
                    {showNotInstalled ? (
                      <ChevronDown className="h-3.5 w-3.5 shrink-0" />
                    ) : (
                      <ChevronRight className="h-3.5 w-3.5 shrink-0" />
                    )}
                    <span className="font-medium text-[var(--ink-secondary)]">
                      其他未安装的兼容工具 ({notInstalledClients.length})
                    </span>
                    {!showNotInstalled && (
                      <span className="truncate text-[11px] text-[var(--ink-muted)]">
                        {notInstalledClients.map(shortClientName).join("、")}
                      </span>
                    )}
                  </span>
                  <span className="shrink-0 text-[11px]">
                    {showNotInstalled ? "收起" : "展开"}
                  </span>
                </button>
                {showNotInstalled && (
                  <div className="grid grid-cols-1 gap-2 border-t border-[var(--border-subtle)] p-3 md:grid-cols-2 xl:grid-cols-3">
                    {notInstalledClients.map((c) => renderCompactClientRow(c, "写入配置"))}
                  </div>
                )}
              </div>
            )}

            {/* Config Snippet Preview Drawer */}
            {previewSnippet && (
              <div className="overflow-hidden rounded-xl border border-[var(--border-strong)] bg-[var(--bg-subtle)] text-[var(--ink-primary)]">
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-default)] px-4 py-2 text-xs">
                  <div className="min-w-0 flex items-center gap-2 flex-wrap">
                    <span className="font-semibold text-[var(--accent)]">
                      配置预览 · {previewSnippet.name}
                    </span>
                    <span className="rounded border border-[var(--border-strong)] bg-[var(--bg-surface)] px-1.5 py-0.5 text-[10px] font-semibold text-[var(--ink-secondary)]">
                      {previewSnippet.topology === "hub" ? "统一入口" : "传统逐库"}
                    </span>
                    <span className="truncate font-mono text-[11px] text-[var(--ink-muted)]">
                      ({previewSnippet.configPath})
                    </span>
                  </div>
                  <div className="flex items-center gap-3">
                    <button
                      type="button"
                      onClick={() => {
                        void copyToClipboard(previewSnippet.text).then((ok) => {
                          if (ok) {
                            setCopiedSnippet(true);
                            onToast("info", "配置内容已复制");
                            setTimeout(() => setCopiedSnippet(false), 1800);
                          }
                        });
                      }}
                      className="inline-flex items-center gap-1 font-semibold text-[var(--accent)] hover:underline"
                    >
                      {copiedSnippet ? (
                        <Check className="h-3.5 w-3.5 text-emerald-500" />
                      ) : (
                        <Copy className="h-3.5 w-3.5" />
                      )}
                      {copiedSnippet ? "已复制" : "复制配置"}
                    </button>
                    <button
                      type="button"
                      onClick={() => setPreviewSnippet(null)}
                      className="text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
                    >
                      <X className="h-4 w-4" />
                    </button>
                  </div>
                </div>
                {(() => {
                  const summary = summarizePreviewDiff(previewSnippet);
                  return (
                    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-subtle)] bg-[var(--bg-surface)]/70 px-4 py-2 text-[11px]">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-medium text-[var(--ink-secondary)]">变更预览：</span>
                        {summary.addCount > 0 && (
                          <span className="inline-flex items-center gap-1 rounded bg-emerald-50 px-1.5 py-0.5 font-mono text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300">
                            + 新增 {previewSnippet.willAdd.join(", ")}
                          </span>
                        )}
                        {summary.keepCount > 0 && (
                          <span className="inline-flex items-center gap-1 rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 font-mono text-[var(--ink-secondary)]">
                            = 保留 {previewSnippet.willKeep.join(", ")}
                          </span>
                        )}
                        {summary.removeCount > 0 && (
                          <span className="inline-flex items-center gap-1 rounded bg-rose-50 px-1.5 py-0.5 font-mono text-rose-700 dark:bg-rose-950/60 dark:text-rose-300">
                            - 移除旧项 {previewSnippet.willRemove.join(", ")}
                          </span>
                        )}
                        {!summary.hasChanges && summary.keepCount === 0 && (
                          <span className="text-[var(--ink-muted)]">当前无待变更项</span>
                        )}
                      </div>
                      <span className="text-[var(--ink-muted)]">
                        第三方 MCP 保持不动，自动备份 .wctx.bak
                      </span>
                    </div>
                  );
                })()}
                <pre className="max-h-60 overflow-auto p-3.5 font-mono text-xs text-[var(--ink-secondary)]">
                  {previewSnippet.text}
                </pre>
              </div>
            )}
          </section>

          {/* Connected Remote wiki-context Management */}
          {remoteVaults.length > 0 && (
            <section className="space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <h2 className="text-[14px] font-bold text-[var(--ink-primary)]">
                    已连接的远程 wiki-context
                  </h2>
                  <p className="text-xs text-[var(--ink-muted)]">
                    {disconnectedRemoteCount > 0 || revokedRemoteCount > 0
                      ? `共 ${remoteHostGroups.length} 台主机 · ${remoteVaults.length} 个库（${remoteVaults.length - disconnectedRemoteCount - revokedRemoteCount} 个已连接${revokedRemoteCount > 0 ? ` · ${revokedRemoteCount} 个权限已收回` : ""}${disconnectedRemoteCount > 0 ? ` · ${disconnectedRemoteCount} 个已断开，可随时一键重连` : ""}）`
                      : `共 ${remoteHostGroups.length} 台主机 · ${remoteVaults.length} 个远程共享知识库，可按主机一键全部断开/重连，或单独更新密钥与测试连通`}
                  </p>
                </div>
              </div>

              <div className="space-y-4">
                {remoteHostGroups.map((group) => {
                  const hostBusy = hostBatchBusy[group.key] || "";
                  const reconnectableCount = group.disconnectedIds.length + group.revokedIds.length;
                  return (
                    <div
                      key={group.key}
                      className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)]/80 p-3.5"
                    >
                      <div className="mb-3 flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-subtle)] pb-2.5">
                        <div className="flex min-w-0 flex-wrap items-center gap-2">
                          <Server className="h-4 w-4 shrink-0 text-[var(--accent)]" />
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
                        </div>
                        <div className="flex flex-wrap items-center gap-1.5">
                          {reconnectableCount > 0 && (
                            <button
                              type="button"
                              disabled={Boolean(hostBusy)}
                              onClick={() => void handleBatchReconnectHost(group)}
                              className="inline-flex items-center gap-1 rounded-lg bg-[var(--accent)] px-2.5 py-1 text-[11px] font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                            >
                              {hostBusy === "reconnect" ? (
                                <Loader2 className="h-3 w-3 animate-spin" />
                              ) : (
                                <Link2 className="h-3 w-3" />
                              )}
                              {hostBusy === "reconnect"
                                ? "重连中..."
                                : `一键全部重连 (${reconnectableCount})`}
                            </button>
                          )}
                          {group.connectedIds.length > 0 && (
                            <button
                              type="button"
                              disabled={Boolean(hostBusy)}
                              onClick={() => void handleBatchDisconnectHost(group)}
                              className="inline-flex items-center gap-1 rounded-lg border border-rose-200 bg-rose-50/70 px-2.5 py-1 text-[11px] font-semibold text-rose-700 hover:bg-rose-100 dark:border-rose-800 dark:bg-rose-950/35 dark:text-rose-300 disabled:opacity-50"
                            >
                              {hostBusy === "disconnect" ? (
                                <Loader2 className="h-3 w-3 animate-spin" />
                              ) : (
                                <Unlink className="h-3 w-3" />
                              )}
                              {hostBusy === "disconnect"
                                ? "断开中..."
                                : `一键全部断开 (${group.connectedIds.length})`}
                            </button>
                          )}
                        </div>
                      </div>
                      <div className="space-y-2.5">
                        {group.vaults.map((rv) => {
                  const busyKind = remoteBusy[rv.id] || "";
                  const isEditing = editingRemoteId === rv.id;
                  const isDisconnected = Boolean(rv.disconnected);
                  const isAccessRevoked = !isDisconnected && Boolean(rv.access_revoked);
                  const isConfirmingDisconnect = confirmDisconnectId === rv.id;
                  const isConfirmingRemove = confirmRemoveId === rv.id;
                  return (
                    <div
                      key={rv.id}
                      className={`rounded-xl border p-4 text-xs transition-colors ${
                        isDisconnected
                          ? "border-[var(--border-default)] bg-[var(--bg-muted)]/60 opacity-75"
                          : isAccessRevoked
                            ? "border-amber-300 bg-amber-50/40 dark:border-amber-800 dark:bg-amber-950/20"
                            : rv.ready
                              ? "border-[var(--border-default)] bg-[var(--bg-subtle)]"
                              : "border-rose-300 bg-rose-50/40 dark:border-rose-800 dark:bg-rose-950/20"
                      }`}
                    >
                      <div className="flex flex-wrap items-start justify-between gap-3">
                        <div className="min-w-0 flex-1">
                          <div className="flex flex-wrap items-center gap-2">
                            <span
                              className={`text-[13px] font-bold ${
                                isDisconnected
                                  ? "text-[var(--ink-muted)]"
                                  : "text-[var(--ink-primary)]"
                              }`}
                            >
                              {rv.name}
                            </span>
                            <span className="rounded bg-[var(--bg-muted)] px-1.5 py-0.5 font-mono text-[11px] text-[var(--ink-secondary)]">
                              {rv.id}
                              {rv.remote_vault_id && rv.remote_vault_id !== rv.id
                                ? ` → ${rv.remote_vault_id}`
                                : ""}
                            </span>
                            <span
                              className={`rounded-md px-2 py-0.5 text-[11px] font-semibold ${
                                isDisconnected
                                  ? "bg-slate-200 text-slate-600 dark:bg-slate-800 dark:text-slate-400"
                                  : isAccessRevoked
                                    ? "bg-amber-100 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300"
                                    : rv.ready
                                      ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300"
                                      : "bg-rose-100 text-rose-700 dark:bg-rose-950/60 dark:text-rose-300"
                              }`}
                            >
                              {isDisconnected ? "已断开" : isAccessRevoked ? "权限已收回" : rv.ready ? "已连接" : "连接异常"}
                            </span>
                          </div>
                          <div className="mt-1.5 flex flex-wrap items-center gap-x-4 gap-y-1 font-mono text-[11px] text-[var(--ink-muted)]">
                            <span className="truncate">{rv.gateway_url || rv.mcp_url}</span>
                            {rv.remote_uid && (
                              <span>
                                账号：{rv.remote_uid}
                                {(rv.remote_groups || []).length > 0
                                  ? ` (${(rv.remote_groups || []).join(", ")})`
                                  : ""}
                              </span>
                            )}
                            <span>密钥：{rv.token_masked || "未配置"}</span>
                            <span>{rv.docs} 篇文档</span>
                          </div>
                          {isDisconnected && (
                            <div className="mt-1.5 text-[11px] text-[var(--ink-muted)]">
                              已手动断开并从本机 AI 工具暂时摘除，已保留地址与密钥，点击右侧「一键重连」即可恢复。
                            </div>
                          )}
                          {isAccessRevoked && (
                            <div className="mt-2 flex items-start gap-1.5 rounded-lg border border-amber-200 bg-amber-50 px-2.5 py-1.5 text-[11px] text-amber-800 dark:border-amber-800/80 dark:bg-amber-950/50 dark:text-amber-300">
                              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                              <span>
                                {rv.access_revoked_reason || "服务端令牌已收回该知识库的访问权限"}。已自动从本机 AI 工具与内置问答摘除；若服务端重新授权将自动恢复。
                              </span>
                            </div>
                          )}
                          {!isDisconnected && !isAccessRevoked && !rv.ready && rv.online_error && (
                            <div className="mt-2 flex items-start gap-1.5 rounded-lg border border-rose-200 bg-rose-50 px-2.5 py-1.5 text-[11px] text-rose-800 dark:border-rose-800/80 dark:bg-rose-950/50 dark:text-rose-300">
                              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                              <span>{rv.online_error}（如服务端已重置密钥，请点击右侧「更新密钥 / 地址」）</span>
                            </div>
                          )}
                        </div>

                        <div className="flex flex-wrap items-center gap-1.5">
                          {isDisconnected || isAccessRevoked ? (
                            <>
                              <button
                                type="button"
                                disabled={Boolean(busyKind)}
                                onClick={() => void handleReconnectRemote(rv)}
                                className="inline-flex items-center gap-1 rounded-lg bg-[var(--accent)] px-3 py-1.5 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                              >
                                {busyKind === "reconnect" ? (
                                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                                ) : isAccessRevoked ? (
                                  <RefreshCw className="h-3.5 w-3.5" />
                                ) : (
                                  <Link2 className="h-3.5 w-3.5" />
                                )}
                                {busyKind === "reconnect"
                                  ? isAccessRevoked
                                    ? "检测中..."
                                    : "重连中..."
                                  : isAccessRevoked
                                    ? "重新检测"
                                    : "一键重连"}
                              </button>
                              <button
                                type="button"
                                disabled={Boolean(busyKind)}
                                onClick={() => startEditRemote(rv)}
                                className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 font-medium disabled:opacity-50 ${
                                  isEditing
                                    ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                                    : "border-[var(--border-strong)] bg-[var(--bg-surface)] text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
                                }`}
                              >
                                <KeyRound className="h-3.5 w-3.5" />
                                {isEditing ? "收起编辑" : "更新密钥 / 地址"}
                              </button>
                              {isConfirmingRemove ? (
                                <div className="inline-flex items-center gap-1">
                                  <button
                                    type="button"
                                    disabled={Boolean(busyKind)}
                                    onClick={() => void handleRemoveRemote(rv)}
                                    className="rounded-lg bg-rose-600 px-2.5 py-1.5 font-semibold text-white hover:bg-rose-700 disabled:opacity-50"
                                  >
                                    {busyKind === "remove" ? "移除中..." : "确认移除"}
                                  </button>
                                  <button
                                    type="button"
                                    disabled={Boolean(busyKind)}
                                    onClick={() => setConfirmRemoveId(null)}
                                    className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-1.5 text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                                  >
                                    取消
                                  </button>
                                </div>
                              ) : (
                                <button
                                  type="button"
                                  disabled={Boolean(busyKind)}
                                  onClick={() => {
                                    setConfirmRemoveId(rv.id);
                                    setConfirmDisconnectId(null);
                                  }}
                                  className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-medium text-[var(--ink-muted)] hover:border-rose-300 hover:bg-rose-50 hover:text-rose-600 dark:hover:bg-rose-950/40 dark:hover:text-rose-400 disabled:opacity-50"
                                >
                                  <Trash2 className="h-3.5 w-3.5" />
                                  彻底移除
                                </button>
                              )}
                            </>
                          ) : (
                            <>
                              <button
                                type="button"
                                disabled={Boolean(busyKind)}
                                onClick={() => void handleTestRemote(rv)}
                                className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)] disabled:opacity-50"
                              >
                                {busyKind === "test" ? (
                                  <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent)]" />
                                ) : (
                                  <RefreshCw className="h-3.5 w-3.5 text-[var(--accent)]" />
                                )}
                                测试连接
                              </button>
                              <button
                                type="button"
                                disabled={Boolean(busyKind)}
                                onClick={() => startEditRemote(rv)}
                                className={`inline-flex items-center gap-1 rounded-lg px-2.5 py-1.5 font-semibold disabled:opacity-50 ${
                                  isEditing
                                    ? "border border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                                    : "bg-[var(--accent)] text-white hover:bg-[var(--accent-hover)]"
                                }`}
                              >
                                <KeyRound className="h-3.5 w-3.5" />
                                {isEditing ? "收起编辑" : "更新密钥 / 地址"}
                              </button>
                              {isConfirmingDisconnect ? (
                                <div className="inline-flex items-center gap-1">
                                  <button
                                    type="button"
                                    disabled={Boolean(busyKind)}
                                    onClick={() => void handleDisconnectRemote(rv)}
                                    className="rounded-lg bg-slate-700 px-2.5 py-1.5 font-semibold text-white hover:bg-slate-800 dark:bg-slate-600 dark:hover:bg-slate-500 disabled:opacity-50"
                                  >
                                    {busyKind === "disconnect" ? "断开中..." : "确认断开"}
                                  </button>
                                  <button
                                    type="button"
                                    disabled={Boolean(busyKind)}
                                    onClick={() => setConfirmDisconnectId(null)}
                                    className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-1.5 text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                                  >
                                    取消
                                  </button>
                                </div>
                              ) : (
                                <button
                                  type="button"
                                  disabled={Boolean(busyKind)}
                                  onClick={() => {
                                    setConfirmDisconnectId(rv.id);
                                    setConfirmRemoveId(null);
                                  }}
                                  className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-medium text-rose-600 hover:bg-rose-50 dark:text-rose-400 dark:hover:bg-rose-950/40 disabled:opacity-50"
                                >
                                  <Unlink className="h-3.5 w-3.5" />
                                  断开
                                </button>
                              )}
                            </>
                          )}
                        </div>
                      </div>

                      {isEditing && (
                        <form
                          method="POST"
                          onSubmit={(e) => {
                            e.preventDefault();
                            void handleUpdateRemote(rv);
                          }}
                          className="mt-3 space-y-2.5 border-t border-[var(--border-default)] pt-3"
                        >
                          <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                            <div>
                              <label
                                htmlFor={`net-remote-url-${rv.id}`}
                                className="mb-1 block font-medium text-[var(--ink-secondary)]"
                              >
                                网关地址
                              </label>
                              <input
                                id={`net-remote-url-${rv.id}`}
                                name="gateway_url"
                                type="url"
                                value={editRemoteUrl}
                                onChange={(e) => setEditRemoteUrl(e.target.value)}
                                placeholder="http://100.64.195.4:8090"
                                className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs text-[var(--ink-primary)] focus-visible:outline-2 focus-visible:outline-[var(--accent)]"
                              />
                            </div>
                            <div>
                              <label
                                htmlFor={`net-remote-tok-${rv.id}`}
                                className="mb-1 block font-medium text-[var(--ink-secondary)]"
                              >
                                新访问密钥（仅更新地址时可留空）
                              </label>
                              <div className="relative flex items-center">
                                <input
                                  id={`net-remote-tok-${rv.id}`}
                                  name="token"
                                  type={editRemoteShowToken ? "text" : "password"}
                                  value={editRemoteToken}
                                  onChange={(e) => setEditRemoteToken(e.target.value)}
                                  placeholder="粘贴服务端新发放的 wctx_..."
                                  className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] py-1.5 pr-8 pl-2.5 font-mono text-xs text-[var(--ink-primary)] focus-visible:outline-2 focus-visible:outline-[var(--accent)]"
                                />
                                <button
                                  type="button"
                                  aria-label={editRemoteShowToken ? "隐藏密钥" : "显示密钥"}
                                  onClick={() => setEditRemoteShowToken((s) => !s)}
                                  className="absolute right-2 text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
                                >
                                  {editRemoteShowToken ? (
                                    <EyeOff className="h-3.5 w-3.5" />
                                  ) : (
                                    <Eye className="h-3.5 w-3.5" />
                                  )}
                                </button>
                              </div>
                            </div>
                          </div>

                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <label className="inline-flex cursor-pointer items-center gap-1.5 text-[var(--ink-secondary)]">
                              <input
                                type="checkbox"
                                checked={editRemoteSyncClients}
                                onChange={(e) => setEditRemoteSyncClients(e.target.checked)}
                              />
                              <span>同时同步更新本机已安装的 AI 工具配置（保留其余知识库）</span>
                            </label>
                            <div className="flex items-center gap-2">
                              <button
                                type="button"
                                disabled={busyKind === "update"}
                                onClick={() => setEditingRemoteId(null)}
                                className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-3 py-1.5 font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                              >
                                取消
                              </button>
                              <button
                                type="submit"
                                disabled={busyKind === "update"}
                                className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3.5 py-1.5 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                              >
                                {busyKind === "update" ? (
                                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                                ) : (
                                  <Check className="h-3.5 w-3.5" />
                                )}
                                {busyKind === "update" ? "验证更新中..." : "验证并保存"}
                              </button>
                            </div>
                          </div>
                        </form>
                      )}
                    </div>
                  );
                        })}
                      </div>
                    </div>
                  );
                })}
              </div>
            </section>
          )}

          {/* Section 2 (Secondary): Multi-Device Sharing & Pairing */}
          <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
            {/* Provider Card (Unified Token-First Flow) */}
            <section className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4 text-xs">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-[13px] font-bold text-[var(--ink-primary)]">
                  <KeyRound className="h-4 w-4 text-[var(--accent)]" />
                  共享给另一台电脑
                </div>
                <button
                  type="button"
                  onClick={() => setShowCreateToken((v) => !v)}
                  className="inline-flex items-center gap-1 rounded-md border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1 text-[11px] font-semibold text-[var(--accent)] hover:bg-[var(--accent-soft)]"
                >
                  <Plus className="h-3 w-3" />
                  {showCreateToken ? "收起新建" : "新建令牌"}
                </button>
              </div>

              <p className="mt-1.5 text-[var(--ink-muted)]">
                先选择一个访问令牌（没有就点「新建令牌」现场创建）；生成的一次性配对码和 AI 安装指令都会直接绑定该令牌，兑换时不再额外签发重复令牌。
              </p>

              <div className="mt-3 space-y-3">
                {/* Inline Create Token Form */}
                {showCreateToken && (
                  <div className="space-y-2.5 rounded-lg border border-[var(--accent)]/40 bg-[var(--bg-surface)] p-3">
                    <div className="font-semibold text-[var(--ink-primary)]">新建并选用访问令牌</div>
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                      <div>
                        <label className="mb-1 block text-[11px] font-medium text-[var(--ink-secondary)]">
                          备注名称（推荐填姓名或设备）
                        </label>
                        <input
                          value={newTokenLabel}
                          onChange={(e) => setNewTokenLabel(e.target.value)}
                          placeholder="例如：莱总"
                          className="w-full rounded-md border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                        />
                      </div>
                      <div>
                        <label className="mb-1 block text-[11px] font-medium text-[var(--ink-secondary)]">
                          账号标识（可选，默认跟随备注）
                        </label>
                        <input
                          value={newTokenUid}
                          onChange={(e) => setNewTokenUid(e.target.value)}
                          placeholder="例如：lai"
                          className="w-full rounded-md border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-2.5 py-1.5 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                        />
                      </div>
                    </div>

                    <div>
                      <div className="mb-1 text-[11px] font-medium text-[var(--ink-secondary)]">
                        授权知识库{!newTokenVaultsEditable && "（由所选用户组固定，不可修改）"}
                      </div>
                      {newTokenVaultsEditable ? (
                      <div className="flex flex-wrap gap-1.5">
                        <button
                          type="button"
                          onClick={() => setNewTokenAllowAll((v) => !v)}
                          className={`rounded-md border px-2.5 py-1 font-semibold ${
                            newTokenAllowAll
                              ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                              : "border-[var(--border-default)] bg-[var(--bg-subtle)] text-[var(--ink-secondary)]"
                          }`}
                        >
                          {newTokenAllowAll ? "✓ " : ""}全部知识库 (*)
                        </button>
                        {!newTokenAllowAll &&
                          localVaults.map((v) => {
                            const on = newTokenVaults.includes(v.id);
                            return (
                              <button
                                key={v.id}
                                type="button"
                                onClick={() =>
                                  setNewTokenVaults((prev) =>
                                    on ? prev.filter((x) => x !== v.id) : [...prev, v.id],
                                  )
                                }
                                className={`rounded-md border px-2.5 py-1 font-semibold ${
                                  on
                                    ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                                    : "border-[var(--border-default)] bg-[var(--bg-subtle)] text-[var(--ink-secondary)]"
                                }`}
                              >
                                {v.name}
                              </button>
                            );
                          })}
                      </div>
                      ) : (
                        <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-[var(--ink-secondary)]">
                          {vaultsForGroupSelection(selectedNewTokenGroup, groupVaults).map((vid) => (
                            <span key={vid} className="rounded-md bg-[var(--accent-soft)] px-2 py-0.5 font-semibold text-[var(--accent)]">
                              {vid === "*" ? "全部知识库" : (localVaults.find((v) => v.id === vid)?.name || vid)}
                            </span>
                          ))}
                          <span className="text-[var(--ink-muted)]">（只有 reader 可自由勾选）</span>
                        </div>
                      )}
                    </div>

                    <div className="flex flex-wrap gap-4">
                      <div>
                        <div className="mb-1 text-[11px] font-medium text-[var(--ink-secondary)]">用户组</div>
                        <div className="flex flex-wrap gap-1.5">
                          {groupOptions.map((opt) => {
                            const on = selectedNewTokenGroup === opt.id;
                            return (
                              <button
                                key={opt.id}
                                type="button"
                                title={opt.hint}
                                onClick={() => setNewTokenGroups([opt.id])}
                                className={`rounded-md border px-2 py-0.5 font-mono font-semibold ${
                                  on
                                    ? "border-emerald-400 bg-emerald-50 text-emerald-800 dark:border-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300"
                                    : "border-[var(--border-default)] bg-[var(--bg-subtle)] text-[var(--ink-secondary)]"
                                }`}
                              >
                                {opt.label}
                              </button>
                            );
                          })}
                        </div>
                      </div>
                      <div>
                        <div className="mb-1 text-[11px] font-medium text-[var(--ink-secondary)]">云端大模型访问</div>
                        <div className="flex flex-wrap gap-1.5">
                          {(
                            [
                              { id: "allow", label: "允许云端大模型" },
                              { id: "only_local", label: "仅本机模型" },
                              { id: "forbid", label: "禁止大模型访问" },
                            ] as { id: LlmEgressPolicy; label: string }[]
                          ).map((opt) => (
                            <button
                              key={opt.id}
                              type="button"
                              onClick={() => setNewTokenLlmEgress(opt.id)}
                              className={`rounded-md border px-2 py-0.5 font-medium ${
                                newTokenLlmEgress === opt.id
                                  ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                                  : "border-[var(--border-default)] bg-[var(--bg-subtle)] text-[var(--ink-secondary)]"
                              }`}
                            >
                              {opt.label}
                            </button>
                          ))}
                        </div>
                      </div>
                    </div>

                    <div className="flex items-center justify-end gap-2 pt-1">
                      {tokens.length > 0 && (
                        <button
                          type="button"
                          onClick={() => setShowCreateToken(false)}
                          className="rounded-md border border-[var(--border-default)] px-2.5 py-1 text-[11px] text-[var(--ink-secondary)] hover:bg-[var(--bg-subtle)]"
                        >
                          取消
                        </button>
                      )}
                      <button
                        type="button"
                        disabled={creatingToken || (!newTokenLabel.trim() && !newTokenUid.trim())}
                        onClick={() => void handleCreateAndSelectToken()}
                        className="inline-flex items-center gap-1 rounded-md bg-[var(--accent)] px-3 py-1.5 text-[11px] font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-40"
                      >
                        {creatingToken ? <Loader2 className="h-3 w-3 animate-spin" /> : <Check className="h-3 w-3" />}
                        {creatingToken ? "创建中..." : "创建并选用"}
                      </button>
                    </div>
                  </div>
                )}

                {/* Token Selector */}
                {tokens.length > 0 && (
                  <div>
                    <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                      1. 选择要绑定的令牌
                    </label>
                    <select
                      value={selectedShareTokenId}
                      onChange={(e) => handleSelectShareToken(e.target.value)}
                      className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                    >
                      {tokens.map((t) => {
                        const flags: string[] = [];
                        if (t.disabled) flags.push("已禁用");
                        if (t.expired) flags.push("已过期");
                        if (!t.copyable) flags.push("未存原文");
                        const suffix = flags.length > 0 ? ` [${flags.join("·")}]` : "";
                        return (
                          <option key={t.id} value={t.id}>
                            {t.label || t.uid} ({t.uid} · 角色: {(t.groups || []).join(",")}){suffix}
                          </option>
                        );
                      })}
                    </select>
                    {selectedShareToken && (
                      <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px] text-[var(--ink-muted)]">
                        <span>
                          授权知识库：
                          {(selectedShareToken.allowed_vaults || ["*"]).includes("*")
                            ? "全部知识库 (*)"
                            : (selectedShareToken.allowed_vaults || []).join(", ")}
                        </span>
                        <span>·</span>
                        <span>
                          {selectedShareToken.expires_at
                            ? `有效期至 ${formatShanghaiDateTime(selectedShareToken.expires_at)}（上海时间）`
                            : "长期有效（无过期时间）"}
                        </span>
                      </div>
                    )}
                    {selectedShareToken && selectedShareToken.disabled && (
                      <p className="mt-1 text-[11px] text-amber-700 dark:text-amber-300">
                        该令牌已被禁用，请先前往「共享权限」启用或新建令牌。
                      </p>
                    )}
                    {selectedShareToken && selectedShareToken.expired && (
                      <p className="mt-1 text-[11px] text-amber-700 dark:text-amber-300">
                        该令牌已过期，请先前往「共享权限」延长有效期或新建令牌。
                      </p>
                    )}
                    {selectedShareToken && !selectedShareToken.copyable && (
                      <p className="mt-1 text-[11px] text-amber-700 dark:text-amber-300">
                        该密钥创建于旧版本未保存原文，无法通过配对码或指令下发；请先到「共享权限」点击「重置密钥」或点击右上角「新建令牌」。
                      </p>
                    )}
                  </div>
                )}

                {tokens.length === 0 && !showCreateToken && (
                  <div className="rounded-lg border border-dashed border-[var(--border-strong)] bg-[var(--bg-surface)] p-3 text-[var(--ink-muted)]">
                    当前还没有任何访问令牌，请点击右上角「新建令牌」创建一个后再生成配对码或 AI 安装指令。
                  </div>
                )}

                {/* Endpoint Selector (for long-lived AI prompt) */}
                <div>
                  <div className="mb-1 flex flex-wrap items-center justify-between gap-1">
                    <label className="font-medium text-[var(--ink-secondary)]">
                      2. 访问地址（用于长期 AI 安装指令，配对码自动使用局域网 / Tailscale）
                    </label>
                    <span className="text-[11px] text-[var(--ink-muted)]">
                      多选时对方 AI 会自动选通
                    </span>
                  </div>

                  {allEndpointOptions.length > 0 ? (
                    <div className="flex flex-wrap gap-1.5">
                      {allEndpointOptions.map((ep) => {
                        const on = !disabledEndpointUrls.includes(ep.url);
                        const isCustom = ep.kind === "custom";
                        return (
                          <div
                            key={ep.url}
                            className={`inline-flex items-center rounded-md border text-[11px] ${
                              on
                                ? "border-[var(--accent)] bg-[var(--accent-soft)] font-semibold text-[var(--accent)]"
                                : "border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-secondary)] opacity-75"
                            }`}
                          >
                            <button
                              type="button"
                              onClick={() => toggleEndpointUrl(ep.url)}
                              className="inline-flex items-center gap-1 px-2 py-1 font-mono"
                              title={on ? "点击取消纳入指令" : "点击纳入指令"}
                            >
                              <span className="rounded bg-black/5 px-1 py-0.2 text-[10px] font-sans dark:bg-white/10">
                                {ep.label}
                              </span>
                              <span>{ep.url}</span>
                            </button>
                            {isCustom && (
                              <button
                                type="button"
                                onClick={() => handleRemoveCustomShareUrl(ep.url)}
                                className="pr-1.5 text-[var(--ink-muted)] hover:text-rose-600"
                                title="删除自定义地址"
                              >
                                <X className="h-3 w-3" />
                              </button>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  ) : (
                    <div className="rounded-lg border border-dashed border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[11px] text-[var(--ink-muted)]">
                      未检测到可用网卡地址，请在下方添加公网 IP、Tailscale IP 或域名。
                    </div>
                  )}

                  <div className="mt-2 flex items-center gap-1.5">
                    <input
                      value={customUrlInput}
                      onChange={(e) => setCustomUrlInput(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") {
                          e.preventDefault();
                          handleAddCustomShareUrl();
                        }
                      }}
                      placeholder="追加公网 IP 或域名，如 http://47.92.x.x:8090 或 https://kb.company.com"
                      className="min-w-0 flex-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                    />
                    <button
                      type="button"
                      disabled={!customUrlInput.trim()}
                      onClick={handleAddCustomShareUrl}
                      className="shrink-0 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-semibold text-[var(--ink-secondary)] hover:border-[var(--accent)] hover:text-[var(--accent)] disabled:opacity-40"
                    >
                      添加地址
                    </button>
                  </div>
                </div>

                {/* Action Buttons (all bound to selectedShareToken) */}
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                  <button
                    type="button"
                    disabled={generatingCode || !selectedShareTokenEligible}
                    onClick={() => void handleGenerateCode(false)}
                    className="rounded-lg border border-[var(--accent)] bg-[var(--bg-surface)] px-2 py-2 font-semibold text-[var(--accent)] hover:bg-[var(--accent-soft)] disabled:opacity-40"
                  >
                    生成一次性配对码
                  </button>
                  <button
                    type="button"
                    disabled={generatingCode || !selectedShareTokenEligible}
                    onClick={() => void handleGenerateCode(true)}
                    title="生成 15 分钟有效的一次性配对码，并包装成可直接粘贴给 AI 的安装指令"
                    className="inline-flex items-center justify-center gap-1 rounded-lg bg-[var(--accent)] px-2 py-2 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-40"
                  >
                    <Bot className="h-3.5 w-3.5 shrink-0" />
                    AI 指令（配对码）
                  </button>
                  <button
                    type="button"
                    disabled={revealingToken || !selectedShareTokenEligible}
                    onClick={() => void handleGenerateExistingTokenPrompt()}
                    title="直接嵌入已选令牌的长期访问密钥与上方所选地址"
                    className="inline-flex items-center justify-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2 py-2 font-semibold text-[var(--ink-primary)] hover:border-[var(--accent)] hover:text-[var(--accent)] disabled:opacity-40"
                  >
                    <KeyRound className="h-3.5 w-3.5 shrink-0" />
                    {revealingToken ? "生成中…" : "AI 指令（直连密钥）"}
                  </button>
                </div>

                {/* OTP Ticket Readout */}
                {generatedCode && (
                  <div className="overflow-hidden rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] p-3 text-[var(--ink-primary)]">
                    <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                      <span className="font-mono font-semibold text-[var(--chart-amber)]">
                        {remainSec > 0 ? `${fmtCountdown} 后过期` : "已过期"}
                        {" · "}
                        <span className="font-sans text-[var(--ink-secondary)]">
                          绑定令牌「{generatedCode.tokenLabel}」
                        </span>
                      </span>
                      <button
                        type="button"
                        onClick={() => {
                          if (copyCodeTimerRef.current !== null) {
                            window.clearTimeout(copyCodeTimerRef.current);
                            copyCodeTimerRef.current = null;
                          }
                          void copyToClipboard(generatedCode.code).then((ok) => {
                            if (ok) {
                              setCopiedCode(true);
                              onToast("info", "已复制一次性配对码");
                              copyCodeTimerRef.current = window.setTimeout(() => {
                                setCopiedCode(false);
                                copyCodeTimerRef.current = null;
                              }, 1800);
                            } else {
                              onToast("error", "浏览器限制自动复制，请选中下方配对码手动复制");
                            }
                          });
                        }}
                        className="inline-flex items-center gap-1 font-semibold text-[var(--accent)] hover:underline"
                      >
                        {copiedCode ? (
                          <Check className="h-3.5 w-3.5 text-emerald-500" />
                        ) : (
                          <Copy className="h-3.5 w-3.5" />
                        )}
                        {copiedCode ? "已复制" : "复制配对码"}
                      </button>
                    </div>
                    <div className="mt-1.5 select-all break-all rounded-md border border-[var(--border-default)] bg-[var(--bg-subtle)] p-2 font-mono text-xs text-emerald-700 dark:text-emerald-300">
                      {generatedCode.code}
                    </div>
                    <p className="mt-1.5 text-[11px] text-[var(--ink-muted)]">
                      兑换后直接下发令牌「{generatedCode.tokenLabel}」，不会额外创建重复令牌。
                    </p>
                    <div className="mt-2.5 space-y-1.5 border-t border-[var(--border-default)] pt-2.5">
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-semibold text-[var(--ink-secondary)]">
                          {generatedCode.forAgent ? "AI 安装指令（推荐发给同事）" : "也可以发 AI 安装指令"}
                        </span>
                        <button
                          type="button"
                          disabled={remainSec <= 0}
                          onClick={() =>
                            void copyToClipboard(agentPrompt).then((ok) => {
                              if (ok) {
                                setCopiedAgentPrompt(true);
                                onToast("info", "已复制 AI 安装指令：对方粘贴给 AI 即可自动安装 wctx 并完成配对");
                              } else {
                                onToast("error", "浏览器限制自动复制，请展开预览手动复制");
                              }
                            })
                          }
                          className="inline-flex items-center gap-1 font-semibold text-[var(--accent)] hover:underline disabled:opacity-40"
                        >
                          {copiedAgentPrompt ? (
                            <Check className="h-3.5 w-3.5 text-emerald-500" />
                          ) : (
                            <Copy className="h-3.5 w-3.5" />
                          )}
                          {copiedAgentPrompt ? "已复制" : "复制 AI 安装指令"}
                        </button>
                      </div>
                      <p className="text-[11px] text-[var(--ink-muted)]">
                        对方粘贴给 Claude Code / Codex / Cursor 等 AI，AI 会安装 wctx 并执行 <code className="font-mono">wctx remote pair</code> 完成接入；配对码只能用一次，过期后需重新生成。
                      </p>
                      <details>
                        <summary className="cursor-pointer select-none text-[11px] font-medium text-[var(--ink-secondary)] hover:text-[var(--accent)]">
                          预览指令内容
                        </summary>
                        <pre className="mt-1.5 max-h-56 select-all overflow-auto whitespace-pre-wrap rounded-md border border-[var(--border-default)] bg-[var(--bg-subtle)] p-2 font-mono text-[11px]">
                          {agentPrompt}
                        </pre>
                      </details>
                    </div>
                  </div>
                )}

                {/* Long-lived Token AI Prompt Readout */}
                {existingTokenPrompt && selectedShareToken && (
                  <div className="overflow-hidden rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] p-3 text-[var(--ink-primary)]">
                    <div className="flex items-center justify-between gap-2 text-xs">
                      <span className="font-semibold text-emerald-700 dark:text-emerald-300">
                        已生成「{selectedShareToken.label || selectedShareToken.uid}」AI 安装指令
                        {selectedShareToken.expires_at ? "" : "（长期有效）"}
                      </span>
                      <button
                        type="button"
                        onClick={() =>
                          void copyToClipboard(existingTokenPrompt).then((ok) => {
                            if (ok) {
                              setCopiedExistingPrompt(true);
                              onToast("info", "已复制 AI 安装指令，发送给对方粘贴给 AI 即可");
                            } else {
                              onToast("error", "浏览器限制自动复制，请展开下方预览手动复制");
                            }
                          })
                        }
                        className="inline-flex items-center gap-1 font-semibold text-[var(--accent)] hover:underline"
                      >
                        {copiedExistingPrompt ? (
                          <Check className="h-3.5 w-3.5 text-emerald-500" />
                        ) : (
                          <Copy className="h-3.5 w-3.5" />
                        )}
                        {copiedExistingPrompt ? "已复制" : "复制 AI 安装指令"}
                      </button>
                    </div>
                    <details open className="mt-2">
                      <summary className="cursor-pointer select-none text-[11px] font-medium text-[var(--ink-secondary)] hover:text-[var(--accent)]">
                        预览指令内容
                      </summary>
                      <pre className="mt-1.5 max-h-56 select-all overflow-auto whitespace-pre-wrap rounded-md border border-[var(--border-default)] bg-[var(--bg-subtle)] p-2 font-mono text-[11px]">
                        {existingTokenPrompt}
                      </pre>
                    </details>
                  </div>
                )}
              </div>
            </section>

            {/* Consumer Card */}
            <section className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4 text-xs">
              <div className="flex items-center gap-2 text-[13px] font-bold text-[var(--ink-primary)]">
                <Link2 className="h-4 w-4 text-[var(--accent)]" />
                连接其他电脑的知识库
              </div>
              <p className="mt-1 text-[var(--ink-muted)]">
                粘贴对方发来的配对码，自动完成连接并同步到本机 AI 工具。
              </p>

              <textarea
                rows={4}
                value={inputCode}
                onChange={(e) => setInputCode(e.target.value)}
                placeholder="在此粘贴对方发来的配对码..."
                className="mt-3 w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] p-2.5 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
              />

              <button
                type="button"
                disabled={pairingBusy || !inputCode.trim()}
                onClick={() => void handleConnectCode()}
                className="mt-2.5 w-full rounded-lg bg-[var(--accent)] py-2 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-40"
              >
                {pairingBusy ? "正在连接..." : "立即连接"}
              </button>

              <button
                type="button"
                onClick={() => setShowManual((s) => !s)}
                className="mt-2.5 font-medium text-[var(--ink-secondary)] underline hover:text-[var(--ink-primary)]"
              >
                {showManual ? "收起手动填写" : "手动填写地址和密钥"}
              </button>

              {showManual && (
                <div className="mt-2.5 space-y-2 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] p-3">
                  <input
                    value={manualUrl}
                    onChange={(e) => setManualUrl(e.target.value)}
                    placeholder="http://192.168.1.25:8090"
                    className="w-full rounded-md border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-2.5 py-1.5 font-mono text-xs text-[var(--ink-primary)]"
                  />
                  <input
                    type="password"
                    value={manualToken}
                    onChange={(e) => setManualToken(e.target.value)}
                    placeholder="wctx_..."
                    className="w-full rounded-md border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-2.5 py-1.5 font-mono text-xs text-[var(--ink-primary)]"
                  />
                  <button
                    type="button"
                    onClick={() => void handleManualConnect()}
                    className="rounded-md bg-[var(--ink-primary)] px-3 py-1.5 font-semibold text-[var(--bg-surface)] hover:opacity-90"
                  >
                    连接
                  </button>
                </div>
              )}
            </section>
          </div>
        </div>
      </main>

      {/* Right Inspector: Usage Stats + Nearby Devices */}
      <aside className="flex w-full shrink-0 flex-col border-t border-[var(--border-default)] bg-[var(--bg-sidebar)] lg:w-[356px] lg:border-t-0 lg:border-l">
        <div className="border-b border-[var(--border-default)] px-4 py-3">
          <div className="text-xs font-semibold text-[var(--ink-muted)]">使用统计与附近设备</div>
          <div className="mt-1 text-[14px] font-bold text-[var(--ink-primary)]">
            查询活跃度与局域网发现
          </div>
        </div>

        <div className="flex-1 space-y-4 overflow-y-auto p-4 text-xs">
          {/* Unified 24h Client Call Telemetry */}
          <div className="overflow-hidden rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-primary)]">
            <div className="flex items-center justify-between border-b border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-3.5 py-2.5">
              <span className="font-semibold text-[var(--ink-primary)]">
                近 24 小时各工具查询次数
              </span>
              <span className="font-mono font-semibold text-[var(--accent)]">
                {stats?.total_calls ?? 0} 次
              </span>
            </div>

            <div className="divide-y divide-[var(--border-subtle)]">
              {(stats?.by_client || []).length === 0 ? (
                <div className="px-3.5 py-5 text-center text-[var(--ink-muted)]">
                  近 24 小时暂无工具查询记录
                </div>
              ) : (
                (stats?.by_client || []).slice(0, 6).map((row) => {
                  const pct = Math.round((row.count / maxClientCalls) * 100);
                  return (
                    <div key={row.client} className="px-3.5 py-2.5">
                      <div className="flex items-center justify-between">
                        <span className="flex items-center gap-2 font-medium text-[var(--ink-primary)]">
                          <BrandGlyph brand={row.client} className="h-3.5 w-3.5" />
                          <span>{row.client}</span>
                        </span>
                        <span className="font-disp font-bold text-[var(--accent)]">
                          {row.count}
                        </span>
                      </div>
                      <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-[var(--bg-muted)]">
                        <div
                          style={{ width: `${Math.max(4, pct)}%` }}
                          className="h-full rounded-full bg-[var(--chart-stdio)]"
                        />
                      </div>
                    </div>
                  );
                })
              )}
            </div>

            {(stats?.by_tool || []).length > 0 && (
              <div className="border-t border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-3.5 py-2">
                <button
                  type="button"
                  onClick={() => setShowToolDetail((v) => !v)}
                  className="flex w-full items-center justify-between text-left font-medium text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
                >
                  <span>查看接口明细</span>
                  {showToolDetail ? (
                    <ChevronDown className="h-3.5 w-3.5" />
                  ) : (
                    <ChevronRight className="h-3.5 w-3.5" />
                  )}
                </button>
                {showToolDetail && (
                  <div className="mt-2 flex flex-wrap gap-1.5 font-mono">
                    {(stats?.by_tool || []).slice(0, 6).map((t) => (
                      <span
                        key={t.tool}
                        className="rounded border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-0.5 text-[var(--ink-secondary)]"
                      >
                        {t.tool} <strong className="text-[var(--accent)]">{t.count}</strong>
                      </span>
                    ))}
                  </div>
                )}
              </div>
            )}
          </div>

          {/* Nearby Devices */}
          <div className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-3.5">
            <div className="flex items-center justify-between">
              <span className="flex items-center gap-1.5 font-bold text-[var(--ink-primary)]">
                <Globe className="h-3.5 w-3.5 text-[var(--accent)]" /> 附近发现的电脑
              </span>
              <button
                type="button"
                disabled={scanning}
                onClick={() => void scanNetwork(true)}
                className="inline-flex items-center gap-1 rounded-md border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2 py-1 font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
              >
                <RefreshCw className={`h-3 w-3 ${scanning ? "animate-spin text-[var(--accent)]" : ""}`} />
                刷新
              </button>
            </div>

            <p className="mt-1 text-[var(--ink-muted)]">
              {discovery?.tailscale.available
                ? `Tailscale 已连接 (${discovery.tailscale.self_ips.join(", ")})`
                : "正在搜索同一局域网内的设备"}
            </p>

            <div className="mt-3 space-y-2">
              {(discovery?.lan_peers || []).map((p) => (
                <div
                  key={p.instance_id}
                  className="rounded-lg border border-emerald-200 bg-emerald-50/60 p-2.5 dark:border-emerald-800 dark:bg-emerald-950/35"
                >
                  <div className="flex items-center justify-between">
                    <span className="font-semibold text-emerald-950 dark:text-emerald-200">
                      {p.host}
                    </span>
                    <span className="rounded bg-emerald-100 px-1.5 py-0.5 text-emerald-900 dark:bg-emerald-900/60 dark:text-emerald-300">
                      局域网
                    </span>
                  </div>
                  <div className="mt-0.5 font-mono text-emerald-800 dark:text-emerald-400">
                    {p.url}
                  </div>
                </div>
              ))}

              {(discovery?.tailscale.peers || []).slice(0, 6).map((tp) => (
                <div
                  key={tp.hostname}
                  className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] p-2.5"
                >
                  <div className="flex items-center justify-between">
                    <span className="flex items-center gap-1.5 font-semibold text-[var(--ink-primary)]">
                      <Server className="h-3.5 w-3.5 text-[var(--accent)]" /> {tp.hostname}
                    </span>
                    <span
                      className={`rounded px-1.5 py-0.5 font-medium ${
                        tp.online
                          ? "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300"
                          : "bg-[var(--bg-muted)] text-[var(--ink-muted)]"
                      }`}
                    >
                      {tp.online ? "在线" : "离线"}
                    </span>
                  </div>
                  <div className="mt-0.5 font-mono text-[var(--ink-secondary)]">
                    {tp.tailscale_ips[0]}
                  </div>
                </div>
              ))}

              {(discovery?.lan_peers || []).length === 0 &&
                (discovery?.tailscale?.peers || []).length === 0 && (
                  <div className="rounded-lg border border-dashed border-[var(--border-strong)] p-4 text-center text-[var(--ink-muted)]">
                    暂未发现同一局域网内的其他设备，可直接使用左侧配对码连接。
                  </div>
                )}
            </div>
          </div>
        </div>
      </aside>
    </div>
  );
};
