import React, { useEffect, useId, useRef, useState } from "react";
import {
  BookOpen,
  Check,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  FileText,
  Folder,
  Loader2,
  Plus,
  QrCode,
  RefreshCw,
  Search,
  Trash2,
  UserCheck,
  X,
} from "lucide-react";
import { api } from "../api/client";
import type {
  AsyncJobRecord,
  FeishuConnectionItem,
  FeishuNodeItem,
  FeishuQrLoginStatusResponse,
  FeishuSpaceItem,
  FeishuStatusResponse,
} from "../types";

interface FeishuConnectModalProps {
  open: boolean;
  initialConnectionId?: string;
  onClose: () => void;
  onConnected: (vaultId: string, syncJob?: AsyncJobRecord | null) => void;
  onToast: (kind: "success" | "error" | "info", msg: string) => void;
}

const NODE_TYPE_LABELS: Record<string, string> = {
  docx: "文档",
  doc: "旧文档",
  sheet: "表格",
  bitable: "多维表",
  file: "文件",
  mindnote: "思维笔记",
  slides: "幻灯片",
  board: "画板",
};

const REQUIRED_SCOPES = [
  "wiki:wiki:readonly",
  "docx:document:readonly",
  "drive:drive:readonly",
  "drive:export:readonly",
];

interface BreadcrumbStep {
  label: string;
  spaceId: string;
  nodeToken: string;
}

export const FeishuConnectModal: React.FC<FeishuConnectModalProps> = ({
  open,
  initialConnectionId = "",
  onClose,
  onConnected,
  onToast,
}) => {
  const dlgRef = useRef<HTMLDialogElement | null>(null);
  const qrPollRef = useRef<number | null>(null);
  const activeQrSessionIdRef = useRef("");
  const titleId = useId();

  const [status, setStatus] = useState<FeishuStatusResponse | null>(null);
  const [loadingStatus, setLoadingStatus] = useState(false);
  const [selectedConnId, setSelectedConnId] = useState("");
  const [showManualForm, setShowManualForm] = useState(false);
  const [showScopes, setShowScopes] = useState(false);
  const [editingConnId, setEditingConnId] = useState("");

  // QR Login State (Primary UX)
  const [qrDomain, setQrDomain] = useState<"feishu" | "lark">("feishu");
  const [qrStarting, setQrStarting] = useState(false);
  const [qrSession, setQrSession] = useState<FeishuQrLoginStatusResponse | null>(null);

  // Manual App Form (Collapsed Advanced Option)
  const [nameInput, setNameInput] = useState("");
  const [domainInput, setDomainInput] = useState<"feishu" | "lark">("feishu");
  const [appIdInput, setAppIdInput] = useState("");
  const [appSecretInput, setAppSecretInput] = useState("");
  const [savingConn, setSavingConn] = useState(false);
  const [deletingConnId, setDeletingConnId] = useState("");

  // Browser
  const [spaces, setSpaces] = useState<FeishuSpaceItem[]>([]);
  const [nodes, setNodes] = useState<FeishuNodeItem[]>([]);
  const [breadcrumbs, setBreadcrumbs] = useState<BreadcrumbStep[]>([]);
  const [loadingList, setLoadingList] = useState(false);
  const [browseError, setBrowseError] = useState("");
  const [lookupInput, setLookupInput] = useState("");
  const [resolving, setResolving] = useState(false);
  const [customVaultName, setCustomVaultName] = useState("");
  const [connectingKey, setConnectingKey] = useState<string | null>(null);
  const [syncingVaultId, setSyncingVaultId] = useState("");
  const [disconnectingVaultId, setDisconnectingVaultId] = useState("");

  const stopQrPolling = (cancelServer = false) => {
    if (qrPollRef.current !== null) {
      window.clearInterval(qrPollRef.current);
      qrPollRef.current = null;
    }
    const sid = activeQrSessionIdRef.current;
    activeQrSessionIdRef.current = "";
    if (cancelServer && sid) {
      void api.cancelFeishuQrLogin(sid).catch(() => {});
    }
  };

  const loadSpaces = async (connId: string) => {
    if (!connId) return;
    setLoadingList(true);
    setBrowseError("");
    setBreadcrumbs([]);
    setNodes([]);
    try {
      const res = await api.listFeishuSpaces(connId);
      setSpaces(res.spaces || []);
    } catch (err) {
      setSpaces([]);
      setBrowseError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoadingList(false);
    }
  };

  const loadNodes = async (
    connId: string,
    spaceId: string,
    parentNodeToken: string,
    nextCrumbs: BreadcrumbStep[],
  ) => {
    if (!connId || !spaceId) return;
    setLoadingList(true);
    setBrowseError("");
    setBreadcrumbs(nextCrumbs);
    try {
      const res = await api.browseFeishuNodes({
        connection_id: connId,
        space_id: spaceId,
        parent_node_token: parentNodeToken,
      });
      setNodes(res.nodes || []);
    } catch (err) {
      setNodes([]);
      setBrowseError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoadingList(false);
    }
  };

  const loadStatus = async (preferredConnId?: string) => {
    setLoadingStatus(true);
    try {
      const st = await api.getFeishuStatus();
      setStatus(st);
      const conns = st.connections || [];
      if (conns.length === 0) {
        setSelectedConnId("");
        setSpaces([]);
        setNodes([]);
        setBreadcrumbs([]);
      } else {
        const pick =
          (preferredConnId && conns.find((c) => c.id === preferredConnId)?.id) ||
          (initialConnectionId && conns.find((c) => c.id === initialConnectionId)?.id) ||
          (selectedConnId && conns.find((c) => c.id === selectedConnId)?.id) ||
          conns[0].id;
        setSelectedConnId(pick);
        await loadSpaces(pick);
      }
    } catch (err) {
      onToast("error", `获取飞书状态失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setLoadingStatus(false);
    }
  };

  useEffect(() => {
    const dlg = dlgRef.current;
    if (!dlg) return;
    if (open) {
      if (!dlg.open) dlg.showModal();
      void loadStatus(initialConnectionId);
    } else {
      stopQrPolling(true);
      setQrSession(null);
      if (dlg.open) dlg.close();
    }
  }, [open, initialConnectionId]);

  useEffect(() => {
    return () => stopQrPolling(true);
  }, []);

  // Light-dismiss fallback for Safari / macOS WKWebView
  useEffect(() => {
    const dlg = dlgRef.current;
    if (!dlg || "closedBy" in HTMLDialogElement.prototype) return;
    const isOutside = (e: PointerEvent) => {
      const r = dlg.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    let pressedOutside = false;
    const onDown = (e: PointerEvent) => {
      pressedOutside = isOutside(e);
    };
    const onUp = (e: PointerEvent) => {
      if (pressedOutside && isOutside(e) && dlg.open) dlg.close();
      pressedOutside = false;
    };
    dlg.addEventListener("pointerdown", onDown);
    dlg.addEventListener("pointerup", onUp);
    return () => {
      dlg.removeEventListener("pointerdown", onDown);
      dlg.removeEventListener("pointerup", onUp);
    };
  }, []);

  const handleStartQrLogin = async (opts?: { domain?: "feishu" | "lark"; connectionId?: string }) => {
    stopQrPolling(true);
    setQrStarting(true);
    setShowManualForm(false);
    try {
      const snap = await api.startFeishuQrLogin({
        domain: opts?.domain || qrDomain,
        connection_id: opts?.connectionId || undefined,
      });
      setQrSession(snap);
      activeQrSessionIdRef.current = snap.session_id;

      qrPollRef.current = window.setInterval(() => {
        const sid = activeQrSessionIdRef.current;
        if (!sid) {
          stopQrPolling(false);
          return;
        }
        void api
          .getFeishuQrLoginStatus(sid)
          .then((next) => {
            if (activeQrSessionIdRef.current !== sid) return;
            setQrSession(next);
            if (next.state === "succeeded") {
              stopQrPolling(false);
              if (next.status) setStatus(next.status);
              const newCid = next.connection_id || "";
              if (newCid) setSelectedConnId(newCid);
              setQrSession(null);
              onToast(
                "success",
                `已扫码连接飞书账号${next.user_name ? `「${next.user_name}」` : ""}！`,
              );
              if (newCid) {
                void loadSpaces(newCid);
              } else {
                void loadStatus();
              }
            } else if (next.state === "failed" || next.state === "cancelled") {
              stopQrPolling(false);
              // Refresh connection list in case Stage 1 already created the app before Stage 2 failed.
              if (next.connection_id) {
                void loadStatus(next.connection_id);
              }
            }
          })
          .catch(() => {});
      }, 1500);
    } catch (err) {
      onToast("error", `生成二维码失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setQrStarting(false);
    }
  };

  const handleCancelQr = () => {
    stopQrPolling(true);
    setQrSession(null);
  };

  const resetManualForm = (conn?: FeishuConnectionItem) => {
    if (conn) {
      setEditingConnId(conn.id);
      setNameInput(conn.name);
      setDomainInput(conn.domain === "lark" ? "lark" : "feishu");
      setAppIdInput("");
      setAppSecretInput("");
    } else {
      setEditingConnId("");
      setNameInput("");
      setDomainInput("feishu");
      setAppIdInput("");
      setAppSecretInput("");
    }
    setShowManualForm(true);
  };

  const handleSaveConnection = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!editingConnId && (!appIdInput.trim() || !appSecretInput.trim())) {
      onToast("error", "请填写完整的 App ID 与 App Secret");
      return;
    }
    setSavingConn(true);
    try {
      const res = await api.saveFeishuConnection({
        connection_id: editingConnId || undefined,
        name: nameInput.trim(),
        domain: domainInput,
        app_id: appIdInput.trim() || undefined,
        app_secret: appSecretInput.trim() || undefined,
        verify: true,
      });
      setStatus(res.status);
      setShowManualForm(false);
      setEditingConnId("");
      setAppIdInput("");
      setAppSecretInput("");
      setSelectedConnId(res.connection_id);
      if (res.warning) {
        onToast("info", `凭证校验通过，但权限提示：${res.warning}`);
      } else {
        onToast("success", "飞书应用校验通过，凭证已安全保存");
      }
      await loadSpaces(res.connection_id);
    } catch (err) {
      onToast("error", `保存飞书应用失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSavingConn(false);
    }
  };

  const handleDeleteConnection = async (conn: FeishuConnectionItem) => {
    setDeletingConnId(conn.id);
    try {
      const res = await api.deleteFeishuConnection(conn.id);
      setStatus(res.status);
      onToast("info", `已删除飞书账号/应用「${conn.name}」`);
      const rest = res.status.connections || [];
      if (selectedConnId === conn.id) {
        if (rest.length > 0) {
          setSelectedConnId(rest[0].id);
          await loadSpaces(rest[0].id);
        } else {
          setSelectedConnId("");
          setSpaces([]);
          setNodes([]);
          setBreadcrumbs([]);
        }
      }
    } catch (err) {
      onToast("error", err instanceof Error ? err.message : String(err));
    } finally {
      setDeletingConnId("");
    }
  };

  const handleClearUserAuth = async (conn: FeishuConnectionItem) => {
    try {
      const res = await api.clearFeishuUserAuth(conn.id);
      setStatus(res.status);
      onToast("info", "已切换回应用身份");
      await loadSpaces(conn.id);
    } catch (err) {
      onToast("error", err instanceof Error ? err.message : String(err));
    }
  };

  const handleResolveUrl = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedConnId || !lookupInput.trim()) return;
    setResolving(true);
    setBrowseError("");
    try {
      const res = await api.resolveFeishuUrl({
        connection_id: selectedConnId,
        url_or_token: lookupInput.trim(),
      });
      const node = res.node;
      if (!node.space_id) {
        onToast("info", `已识别节点「${node.title}」`);
        return;
      }
      setLookupInput("");
      await loadNodes(selectedConnId, node.space_id, node.node_token, [
        { label: `空间 ${node.space_id.slice(0, 6)}`, spaceId: node.space_id, nodeToken: "" },
        { label: node.title, spaceId: node.space_id, nodeToken: node.node_token },
      ]);
      onToast("success", `已定位到「${node.title}」，可直接接入此节点及其子文档`);
    } catch (err) {
      onToast("error", `定位失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setResolving(false);
    }
  };

  const handleConnectTarget = async (
    spaceId: string,
    nodeToken: string,
    suggestedName: string,
  ) => {
    if (!selectedConnId || !spaceId) return;
    const key = `${spaceId}:${nodeToken}`;
    setConnectingKey(key);
    try {
      const res = await api.connectFeishuSpace({
        connection_id: selectedConnId,
        space_id: spaceId,
        node_token: nodeToken,
        vault_name: customVaultName.trim() || suggestedName,
        sync_now: true,
        async: true,
      });
      setCustomVaultName("");
      onToast("success", `已接入飞书知识库「${res.name}」（只读镜像），正在后台同步文档`);
      const st = await api.getFeishuStatus();
      setStatus(st);
      onConnected(res.vault_id, res.job || null);
    } catch (err) {
      onToast("error", `接入失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setConnectingKey(null);
    }
  };

  const handleSyncVault = async (vaultId: string, name: string) => {
    setSyncingVaultId(vaultId);
    try {
      const job = await api.syncFeishuVault(vaultId, false);
      onToast("info", `已触发飞书知识库「${name}」增量同步`);
      onConnected(vaultId, job || null);
    } catch (err) {
      onToast("error", `触发同步失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSyncingVaultId("");
    }
  };

  const handleDisconnectVault = async (vaultId: string, name: string) => {
    setDisconnectingVaultId(vaultId);
    try {
      const res = await api.disconnectFeishuVault(vaultId);
      setStatus(res.status);
      onToast("info", `已断开飞书知识库「${name}」（本地已同步镜像仍保留）`);
      onConnected("");
    } catch (err) {
      onToast("error", `断开失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setDisconnectingVaultId("");
    }
  };

  const connections = status?.connections || [];
  const connectedVaults = status?.connected_vaults || [];
  const activeConn = connections.find((c) => c.id === selectedConnId) || null;
  const activeCrumb = breadcrumbs[breadcrumbs.length - 1] || null;
  const qrActive =
    qrSession &&
    (qrSession.state === "awaiting_app_scan" || qrSession.state === "awaiting_user_scan");

  const isVaultConnected = (connId: string, spaceId: string, nodeToken: string) =>
    connectedVaults.find(
      (v) =>
        v.connection_id === connId &&
        v.space_id === spaceId &&
        (v.node_token || "") === (nodeToken || ""),
    );

  return (
    <dialog
      ref={dlgRef}
      aria-labelledby={titleId}
      {...({ closedby: "any" } as Record<string, string>)}
      onClose={() => {
        stopQrPolling(true);
        setQrSession(null);
        if (open) onClose();
      }}
      className="m-auto w-[min(94vw,760px)] rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-0 text-[var(--ink-primary)] shadow-2xl"
    >
      <div className="flex max-h-[88vh] flex-col">
        <div className="flex items-start justify-between gap-3 border-b border-[var(--border-subtle)] px-5 py-3.5">
          <div className="flex items-start gap-2.5">
            <span className="mt-0.5 inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-indigo-500/12 text-indigo-600 dark:bg-indigo-500/20 dark:text-indigo-300">
              <BookOpen className="h-4 w-4" />
            </span>
            <div>
              <h1 id={titleId} className="text-[15px] font-bold text-[var(--ink-primary)]">
                连接飞书知识库（只读扫码）
              </h1>
              <p className="mt-0.5 text-xs text-[var(--ink-muted)]">
                使用飞书扫码即可一键授权同步知识空间与云文档，无需手动去开放平台创建应用
              </p>
            </div>
          </div>
          <button
            type="button"
            aria-label="关闭"
            onClick={onClose}
            className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="flex-1 space-y-4 overflow-y-auto p-5 text-xs">
          {/* Active QR Login Card (shown when scanning or when no app exists yet) */}
          {(qrSession || (connections.length === 0 && !loadingStatus && !showManualForm)) && (
            <section className="rounded-2xl border border-indigo-500/30 bg-indigo-500/5 p-5 text-center">
              {qrActive ? (
                <div className="flex flex-col items-center gap-3">
                  <span className="inline-flex items-center gap-1.5 rounded-full bg-indigo-600/12 px-3 py-1 text-[11px] font-semibold text-indigo-700 dark:bg-indigo-500/20 dark:text-indigo-300">
                    <Loader2 className="h-3 w-3 animate-spin" />
                    第 {qrSession.step} / {qrSession.total_steps} 步 ·{" "}
                    {qrSession.state === "awaiting_app_scan"
                      ? "扫码自动创建个人只读应用"
                      : "扫码授权访问你的知识库"}
                  </span>
                  {qrSession.qr_svg_data_uri && (
                    <img
                      src={qrSession.qr_svg_data_uri}
                      alt="飞书扫码授权二维码"
                      className="h-44 w-44 rounded-xl border border-[var(--border-default)] bg-white p-2 shadow-sm"
                    />
                  )}
                  <div className="max-w-md text-xs text-[var(--ink-secondary)]">
                    {qrSession.message}
                  </div>
                  {qrSession.user_code && (
                    <div className="rounded-lg bg-[var(--bg-surface)] px-3 py-1 font-mono text-sm font-bold tracking-wider text-[var(--ink-primary)] shadow-2xs">
                      确认码：{qrSession.user_code}
                    </div>
                  )}
                  <div className="flex flex-wrap items-center justify-center gap-2 pt-1">
                    {qrSession.verification_uri && (
                      <a
                        href={qrSession.verification_uri}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs font-semibold text-[var(--ink-primary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                      >
                        <ExternalLink className="h-3.5 w-3.5" />
                        在浏览器打开确认
                      </a>
                    )}
                    <button
                      type="button"
                      onClick={handleCancelQr}
                      className="rounded-lg px-3 py-1.5 text-xs font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                    >
                      取消
                    </button>
                  </div>
                </div>
              ) : qrSession?.state === "failed" ? (
                <div className="flex flex-col items-center gap-3">
                  <div className="text-sm font-bold text-rose-600 dark:text-rose-400">
                    扫码连接未完成
                  </div>
                  <div className="max-w-md text-xs text-[var(--ink-secondary)]">
                    {qrSession.error || "请重新生成二维码后再试"}
                  </div>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() =>
                        void handleStartQrLogin(
                          qrSession.connection_id
                            ? { connectionId: qrSession.connection_id }
                            : { domain: qrDomain },
                        )
                      }
                      className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-indigo-700"
                    >
                      <QrCode className="h-3.5 w-3.5" />
                      重新生成二维码
                    </button>
                    <button
                      type="button"
                      onClick={() => setQrSession(null)}
                      className="rounded-lg px-3 py-1.5 text-xs text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                    >
                      关闭提示
                    </button>
                  </div>
                </div>
              ) : (
                <div className="flex flex-col items-center gap-3 py-2">
                  <span className="inline-flex h-12 w-12 items-center justify-center rounded-2xl bg-indigo-600/12 text-indigo-600 dark:bg-indigo-500/20 dark:text-indigo-300">
                    <QrCode className="h-6 w-6" />
                  </span>
                  <div>
                    <div className="text-[14px] font-bold text-[var(--ink-primary)]">
                      手机飞书扫一扫，免配置直接连
                    </div>
                    <p className="mt-1 max-w-md text-xs text-[var(--ink-muted)]">
                      无需自己打开开放平台填 App ID、Secret 或回调地址；扫码会自动创建个人只读应用并完成知识库授权。
                    </p>
                  </div>
                  <div className="inline-flex overflow-hidden rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] p-0.5 text-xs">
                    <button
                      type="button"
                      onClick={() => setQrDomain("feishu")}
                      className={`rounded-md px-3 py-1 font-medium ${
                        qrDomain === "feishu"
                          ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                          : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                      }`}
                    >
                      飞书国内版
                    </button>
                    <button
                      type="button"
                      onClick={() => setQrDomain("lark")}
                      className={`rounded-md px-3 py-1 font-medium ${
                        qrDomain === "lark"
                          ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                          : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                      }`}
                    >
                      Lark 国际版
                    </button>
                  </div>
                  <button
                    type="button"
                    disabled={qrStarting}
                    onClick={() => void handleStartQrLogin({ domain: qrDomain })}
                    className="inline-flex items-center gap-2 rounded-xl bg-indigo-600 px-5 py-2 text-xs font-bold text-white shadow-sm hover:bg-indigo-700 disabled:opacity-50"
                  >
                    {qrStarting ? (
                      <Loader2 className="h-4 w-4 animate-spin" />
                    ) : (
                      <QrCode className="h-4 w-4" />
                    )}
                    {qrStarting ? "正在生成二维码..." : "扫码连接飞书（免建应用）"}
                  </button>
                </div>
              )}
            </section>
          )}

          {/* Section 1: Saved Accounts / Apps */}
          {connections.length > 0 && (
            <section className="space-y-2.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 className="text-[13px] font-bold text-[var(--ink-primary)]">
                  已连接的飞书账号 / 应用 ({connections.length})
                </h2>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    disabled={qrStarting}
                    onClick={() => void handleStartQrLogin({ domain: qrDomain })}
                    className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-2.5 py-1 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                  >
                    <QrCode className="h-3.5 w-3.5" /> 扫码连接新账号
                  </button>
                </div>
              </div>

              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                {connections.map((conn) => {
                  const active = conn.id === selectedConnId;
                  return (
                    <div
                      key={conn.id}
                      className={`flex items-start justify-between gap-2 rounded-xl border p-3 transition-colors ${
                        active
                          ? "border-[var(--accent)] bg-[var(--accent-soft)]/35"
                          : "border-[var(--border-default)] bg-[var(--bg-subtle)] hover:border-[var(--border-strong)]"
                      }`}
                    >
                      <button
                        type="button"
                        onClick={() => {
                          setSelectedConnId(conn.id);
                          setShowManualForm(false);
                          void loadSpaces(conn.id);
                        }}
                        className="min-w-0 flex-1 text-left"
                      >
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="truncate font-bold text-[var(--ink-primary)]">
                            {conn.name}
                          </span>
                          <span className="rounded bg-[var(--bg-surface)] px-1.5 py-0.5 text-[10.5px] font-medium text-[var(--ink-secondary)]">
                            {conn.domain === "lark" ? "Lark" : "飞书"}
                          </span>
                        </div>
                        <div className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[11px]">
                          {conn.has_user_auth ? (
                            <span className="inline-flex items-center gap-1 font-medium text-emerald-700 dark:text-emerald-300">
                              <UserCheck className="h-3 w-3" />
                              已扫码授权{conn.user_name ? `：${conn.user_name}` : ""}
                            </span>
                          ) : (
                            <span className="text-[var(--ink-muted)]">应用身份（可点下方一键扫码授权）</span>
                          )}
                          {conn.vault_count > 0 && (
                            <span className="text-[var(--ink-muted)]">· {conn.vault_count} 个库</span>
                          )}
                        </div>
                      </button>
                      <div className="flex shrink-0 items-center gap-1">
                        <button
                          type="button"
                          onClick={() => resetManualForm(conn)}
                          className="rounded px-1.5 py-1 text-[11px] font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-surface)] hover:text-[var(--accent)]"
                        >
                          编辑
                        </button>
                        <button
                          type="button"
                          disabled={deletingConnId === conn.id}
                          onClick={() => void handleDeleteConnection(conn)}
                          title="删除此连接"
                          className="rounded p-1 text-[var(--ink-muted)] hover:bg-rose-500/10 hover:text-rose-600 disabled:opacity-50"
                        >
                          {deletingConnId === conn.id ? (
                            <Loader2 className="h-3.5 w-3.5 animate-spin" />
                          ) : (
                            <Trash2 className="h-3.5 w-3.5" />
                          )}
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>

              {activeConn && (
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-indigo-500/25 bg-indigo-500/6 px-3.5 py-2">
                  <div className="text-[11px] text-[var(--ink-secondary)]">
                    {activeConn.has_user_auth
                      ? `当前使用个人账号${activeConn.user_name ? `「${activeConn.user_name}」` : ""}只读访问你有权限的全部知识空间`
                      : "未完成个人账号扫码授权，目前仅能读取授权给该应用的知识空间"}
                  </div>
                  <div className="flex shrink-0 items-center gap-1.5">
                    {activeConn.has_user_auth ? (
                      <>
                        <button
                          type="button"
                          disabled={qrStarting}
                          onClick={() => void handleStartQrLogin({ connectionId: activeConn.id })}
                          className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1 text-[11px] font-medium text-[var(--ink-primary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                        >
                          重新扫码
                        </button>
                        <button
                          type="button"
                          onClick={() => void handleClearUserAuth(activeConn)}
                          className="rounded-lg px-2 py-1 text-[11px] font-medium text-[var(--ink-muted)] hover:bg-[var(--bg-muted)]"
                        >
                          切回应用身份
                        </button>
                      </>
                    ) : (
                      <button
                        type="button"
                        disabled={qrStarting}
                        onClick={() => void handleStartQrLogin({ connectionId: activeConn.id })}
                        className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-3 py-1.5 text-[11px] font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                      >
                        <QrCode className="h-3 w-3" />
                        扫码授权个人账号
                      </button>
                    )}
                  </div>
                </div>
              )}
            </section>
          )}

          {/* Section 2: Space & Node Browser */}
          {activeConn && (
            <section className="space-y-2.5 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-3.5">
              <form onSubmit={(e) => void handleResolveUrl(e)} className="flex flex-wrap items-center gap-2">
                <div className="relative min-w-[220px] flex-1">
                  <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--ink-muted)]" />
                  <input
                    value={lookupInput}
                    onChange={(e) => setLookupInput(e.target.value)}
                    placeholder="可直接粘贴飞书知识库链接或节点 Token 快速定位..."
                    className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-subtle)] py-1.5 pl-8 pr-3 text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                  />
                </div>
                <button
                  type="submit"
                  disabled={resolving || !lookupInput.trim()}
                  className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs font-semibold text-[var(--ink-primary)] hover:border-[var(--accent)] hover:text-[var(--accent)] disabled:opacity-50"
                >
                  {resolving ? <Loader2 className="h-3 w-3 animate-spin" /> : null}
                  定位
                </button>
              </form>

              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-1 text-xs">
                  <button
                    type="button"
                    onClick={() => void loadSpaces(activeConn.id)}
                    className={`rounded px-1.5 py-0.5 hover:bg-[var(--bg-muted)] ${
                      breadcrumbs.length === 0
                        ? "font-bold text-[var(--ink-primary)]"
                        : "text-[var(--ink-secondary)]"
                    }`}
                  >
                    全部知识空间
                  </button>
                  {breadcrumbs.map((bc, idx) => (
                    <React.Fragment key={`${bc.spaceId}:${bc.nodeToken}`}>
                      <ChevronRight className="h-3 w-3 text-[var(--ink-muted)]" />
                      <button
                        type="button"
                        onClick={() =>
                          void loadNodes(
                            activeConn.id,
                            bc.spaceId,
                            bc.nodeToken,
                            breadcrumbs.slice(0, idx + 1),
                          )
                        }
                        className={`rounded px-1.5 py-0.5 hover:bg-[var(--bg-muted)] ${
                          idx === breadcrumbs.length - 1
                            ? "font-bold text-[var(--ink-primary)]"
                            : "text-[var(--ink-secondary)]"
                        }`}
                      >
                        {bc.label}
                      </button>
                    </React.Fragment>
                  ))}
                </div>
                <button
                  type="button"
                  disabled={loadingList}
                  onClick={() => {
                    if (activeCrumb) {
                      void loadNodes(
                        activeConn.id,
                        activeCrumb.spaceId,
                        activeCrumb.nodeToken,
                        breadcrumbs,
                      );
                    } else {
                      void loadSpaces(activeConn.id);
                    }
                  }}
                  className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] px-2 py-1 text-[11px] text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] disabled:opacity-50"
                >
                  <RefreshCw className={`h-3 w-3 ${loadingList ? "animate-spin" : ""}`} />
                  刷新
                </button>
              </div>

              {activeCrumb && (
                <div className="flex flex-wrap items-center gap-2 rounded-lg bg-[var(--bg-subtle)] p-2">
                  <input
                    value={customVaultName}
                    onChange={(e) => setCustomVaultName(e.target.value)}
                    placeholder={`自定义知识库名称（可选，默认使用「${activeCrumb.label}」）`}
                    className="min-w-[200px] flex-1 rounded-md border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1 text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                  />
                  <button
                    type="button"
                    disabled={connectingKey === `${activeCrumb.spaceId}:${activeCrumb.nodeToken}`}
                    onClick={() =>
                      void handleConnectTarget(
                        activeCrumb.spaceId,
                        activeCrumb.nodeToken,
                        activeCrumb.label,
                      )
                    }
                    className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3 py-1.5 text-xs font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                  >
                    {connectingKey === `${activeCrumb.spaceId}:${activeCrumb.nodeToken}` ? (
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    ) : (
                      <Plus className="h-3.5 w-3.5" />
                    )}
                    {isVaultConnected(activeConn.id, activeCrumb.spaceId, activeCrumb.nodeToken)
                      ? "已接入此位置"
                      : activeCrumb.nodeToken
                        ? "接入当前节点及子文档"
                        : "接入整个知识空间"}
                  </button>
                </div>
              )}

              <div className="max-h-56 overflow-y-auto rounded-lg border border-[var(--border-subtle)] divide-y divide-[var(--border-subtle)]">
                {loadingList ? (
                  <div className="flex items-center justify-center gap-2 py-8 text-[var(--ink-muted)]">
                    <Loader2 className="h-4 w-4 animate-spin" /> 正在读取飞书知识库...
                  </div>
                ) : browseError ? (
                  <div className="px-3 py-4 text-rose-600 dark:text-rose-400">{browseError}</div>
                ) : !activeCrumb ? (
                  spaces.length === 0 ? (
                    <div className="py-6 text-center text-[var(--ink-muted)]">
                      暂未读取到可访问的知识空间（可点击上方「扫码授权个人账号」，或粘贴链接定位）
                    </div>
                  ) : (
                    spaces.map((sp) => {
                      const already = isVaultConnected(activeConn.id, sp.space_id, "");
                      const key = `${sp.space_id}:`;
                      return (
                        <div
                          key={sp.space_id}
                          className="flex items-center justify-between gap-2 px-3 py-2 hover:bg-[var(--bg-subtle)]"
                        >
                          <button
                            type="button"
                            onClick={() =>
                              void loadNodes(activeConn.id, sp.space_id, "", [
                                { label: sp.name, spaceId: sp.space_id, nodeToken: "" },
                              ])
                            }
                            className="flex min-w-0 flex-1 items-center gap-2 text-left"
                          >
                            <Folder className="h-4 w-4 shrink-0 text-indigo-500" />
                            <div className="min-w-0">
                              <div className="truncate font-medium text-[var(--ink-primary)] hover:text-[var(--accent)]">
                                {sp.name}
                              </div>
                              {sp.description && (
                                <div className="truncate text-[11px] text-[var(--ink-muted)]">
                                  {sp.description}
                                </div>
                              )}
                            </div>
                          </button>
                          <button
                            type="button"
                            disabled={connectingKey === key}
                            onClick={() => void handleConnectTarget(sp.space_id, "", sp.name)}
                            className={`shrink-0 rounded-md px-2.5 py-1 text-[11px] font-semibold transition-colors disabled:opacity-50 ${
                              already
                                ? "bg-emerald-500/12 text-emerald-700 dark:text-emerald-300"
                                : "border border-[var(--border-strong)] bg-[var(--bg-surface)] text-[var(--ink-primary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                            }`}
                          >
                            {connectingKey === key ? "接入中..." : already ? "已接入" : "接入"}
                          </button>
                        </div>
                      );
                    })
                  )
                ) : nodes.length === 0 ? (
                  <div className="py-6 text-center text-[var(--ink-muted)]">该节点下暂无子节点</div>
                ) : (
                  nodes.map((nd) => {
                    const already = isVaultConnected(activeConn.id, nd.space_id, nd.node_token);
                    const key = `${nd.space_id}:${nd.node_token}`;
                    const typeLabel = NODE_TYPE_LABELS[nd.obj_type] || nd.obj_type || "节点";
                    return (
                      <div
                        key={nd.node_token}
                        className="flex items-center justify-between gap-2 px-3 py-2 hover:bg-[var(--bg-subtle)]"
                      >
                        {nd.has_child ? (
                          <button
                            type="button"
                            onClick={() =>
                              void loadNodes(activeConn.id, nd.space_id, nd.node_token, [
                                ...breadcrumbs,
                                {
                                  label: nd.title,
                                  spaceId: nd.space_id,
                                  nodeToken: nd.node_token,
                                },
                              ])
                            }
                            className="flex min-w-0 flex-1 items-center gap-2 text-left"
                          >
                            <Folder className="h-4 w-4 shrink-0 text-indigo-500" />
                            <span className="truncate font-medium text-[var(--ink-primary)] hover:text-[var(--accent)]">
                              {nd.title}
                            </span>
                            <span className="shrink-0 rounded bg-[var(--bg-muted)] px-1.5 py-0.5 text-[10px] text-[var(--ink-muted)]">
                              {typeLabel}
                            </span>
                          </button>
                        ) : (
                          <div className="flex min-w-0 flex-1 items-center gap-2 text-[var(--ink-secondary)]">
                            <FileText className="h-3.5 w-3.5 shrink-0 text-[var(--ink-muted)]" />
                            <span className="truncate">{nd.title}</span>
                            <span className="shrink-0 rounded bg-[var(--bg-muted)] px-1.5 py-0.5 text-[10px] text-[var(--ink-muted)]">
                              {typeLabel}
                            </span>
                          </div>
                        )}
                        <button
                          type="button"
                          disabled={connectingKey === key}
                          onClick={() =>
                            void handleConnectTarget(nd.space_id, nd.node_token, nd.title)
                          }
                          className={`shrink-0 rounded-md px-2.5 py-1 text-[11px] font-semibold transition-colors disabled:opacity-50 ${
                            already
                              ? "bg-emerald-500/12 text-emerald-700 dark:text-emerald-300"
                              : "border border-[var(--border-strong)] bg-[var(--bg-surface)] text-[var(--ink-primary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                          }`}
                        >
                          {connectingKey === key ? "接入中..." : already ? "已接入" : "接入"}
                        </button>
                      </div>
                    );
                  })
                )}
              </div>
            </section>
          )}

          {/* Section 3: Connected Feishu Vaults */}
          {connectedVaults.length > 0 && (
            <section className="space-y-2">
              <h2 className="text-[13px] font-bold text-[var(--ink-primary)]">
                已接入的飞书知识库 ({connectedVaults.length})
              </h2>
              <div className="space-y-1.5">
                {connectedVaults.map((v) => {
                  const conn = connections.find((c) => c.id === v.connection_id);
                  return (
                    <div
                      key={v.vault_id}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] px-3 py-2"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="truncate font-semibold text-[var(--ink-primary)]">
                          {v.name}
                        </div>
                        <div className="truncate font-mono text-[11px] text-[var(--ink-muted)]">
                          {conn?.name || v.connection_id} · space:{v.space_id.slice(0, 8)}
                          {v.node_token ? ` / ${v.node_token.slice(0, 8)}` : ""}
                        </div>
                      </div>
                      <div className="flex shrink-0 items-center gap-1.5">
                        <button
                          type="button"
                          disabled={syncingVaultId === v.vault_id}
                          onClick={() => void handleSyncVault(v.vault_id, v.name)}
                          className="inline-flex items-center gap-1 rounded-md border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1 text-[11px] font-semibold text-[var(--ink-primary)] hover:border-[var(--accent)] hover:text-[var(--accent)] disabled:opacity-50"
                        >
                          <RefreshCw
                            className={`h-3 w-3 ${syncingVaultId === v.vault_id ? "animate-spin" : ""}`}
                          />
                          立即同步
                        </button>
                        <button
                          type="button"
                          disabled={disconnectingVaultId === v.vault_id}
                          onClick={() => void handleDisconnectVault(v.vault_id, v.name)}
                          className="rounded-md px-2 py-1 text-[11px] font-medium text-rose-600 hover:bg-rose-500/10 disabled:opacity-50 dark:text-rose-400"
                        >
                          断开
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            </section>
          )}

          {/* Discreet Collapsed Advanced Section: Manual App ID / Secret */}
          <section className="border-t border-[var(--border-subtle)] pt-3">
            <button
              type="button"
              onClick={() => {
                if (!showManualForm) resetManualForm();
                else setShowManualForm(false);
              }}
              className="inline-flex items-center gap-1 text-[11px] font-medium text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
            >
              {showManualForm ? (
                <ChevronDown className="h-3.5 w-3.5" />
              ) : (
                <ChevronRight className="h-3.5 w-3.5" />
              )}
              高级：手动填写已有自建应用（App ID / App Secret）
            </button>

            {showManualForm && (
              <form
                onSubmit={(e) => void handleSaveConnection(e)}
                className="mt-2.5 space-y-3 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4"
              >
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div>
                    <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                      显示名称
                    </label>
                    <input
                      value={nameInput}
                      onChange={(e) => setNameInput(e.target.value)}
                      placeholder="例如：公司自建飞书应用"
                      className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                    />
                  </div>
                  <div>
                    <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                      版本
                    </label>
                    <select
                      value={domainInput}
                      onChange={(e) => setDomainInput(e.target.value as "feishu" | "lark")}
                      className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--ink-primary)]"
                    >
                      <option value="feishu">飞书国内版（open.feishu.cn）</option>
                      <option value="lark">Lark 国际版（open.larksuite.com）</option>
                    </select>
                  </div>
                  <div>
                    <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                      App ID{editingConnId ? "（留空保持不变）" : ""}
                    </label>
                    <input
                      value={appIdInput}
                      onChange={(e) => setAppIdInput(e.target.value)}
                      autoComplete="off"
                      placeholder={editingConnId ? "不修改请留空" : "cli_xxxxxxxxxx"}
                      className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                    />
                  </div>
                  <div>
                    <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                      App Secret{editingConnId ? "（留空保持不变）" : ""}
                    </label>
                    <input
                      type="password"
                      value={appSecretInput}
                      onChange={(e) => setAppSecretInput(e.target.value)}
                      autoComplete="new-password"
                      placeholder={editingConnId ? "不修改请留空" : "应用密钥"}
                      className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                    />
                  </div>
                </div>
                <div>
                  <button
                    type="button"
                    onClick={() => setShowScopes((v) => !v)}
                    className="inline-flex items-center gap-1 text-[11px] text-[var(--ink-secondary)] hover:text-[var(--accent)]"
                  >
                    {showScopes ? (
                      <ChevronDown className="h-3 w-3" />
                    ) : (
                      <ChevronRight className="h-3 w-3" />
                    )}
                    查看所需只读权限清单
                  </button>
                  {showScopes && (
                    <div className="mt-1.5 flex flex-wrap gap-1.5 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] p-2 text-[11px]">
                      {REQUIRED_SCOPES.map((sc) => (
                        <code key={sc} className="rounded bg-[var(--bg-muted)] px-1.5 py-0.5 font-mono">
                          {sc}
                        </code>
                      ))}
                    </div>
                  )}
                </div>
                <div className="flex justify-end gap-2">
                  <button
                    type="button"
                    onClick={() => setShowManualForm(false)}
                    className="rounded-lg px-3 py-1.5 text-xs text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
                  >
                    取消
                  </button>
                  <button
                    type="submit"
                    disabled={savingConn}
                    className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-4 py-1.5 text-xs font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                  >
                    {savingConn ? (
                      <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    ) : (
                      <Check className="h-3.5 w-3.5" />
                    )}
                    {savingConn ? "正在校验..." : "验证并保存"}
                  </button>
                </div>
              </form>
            )}
          </section>
        </div>

        <div className="border-t border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-5 py-2.5 text-[11px] text-[var(--ink-muted)]">
          只读同步飞书文档、表格/多维表及常见附件（≤50MB），凭据仅存于本机 0600 私有文件。
        </div>
      </div>
    </dialog>
  );
};
