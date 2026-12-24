import React, { useEffect, useId, useMemo, useRef, useState } from "react";
import {
  Check,
  ChevronRight,
  FileText,
  Folder,
  GitBranch,
  Loader2,
  Plus,
  RefreshCw,
  Trash2,
  X,
} from "lucide-react";
import { api } from "../api/client";
import type {
  AsyncJobRecord,
  SvnBrowseEntry,
  SvnConnectionItem,
  SvnStatusResponse,
} from "../types";

interface SvnConnectModalProps {
  open: boolean;
  initialConnectionId?: string;
  onClose: () => void;
  onConnected: (vaultId: string, syncJob?: AsyncJobRecord | null) => void;
  onToast: (kind: "success" | "error" | "info", msg: string) => void;
}

function isLikelyPrivateHost(raw: string): boolean {
  const s = raw.trim().toLowerCase();
  if (!s) return false;
  let host = s;
  try {
    if (s.includes("://")) host = new URL(s).hostname;
    else host = s.split("/")[0].split(":")[0];
  } catch {
    host = s.split("/")[0].split(":")[0];
  }
  if (host === "localhost" || host.endsWith(".local")) return true;
  if (/^10\./.test(host) || /^192\.168\./.test(host) || /^127\./.test(host)) return true;
  const m = host.match(/^172\.(\d{1,3})\./);
  if (m) {
    const second = Number(m[1]);
    if (second >= 16 && second <= 31) return true;
  }
  return false;
}

function formatBytes(n: number): string {
  if (!n || n <= 0) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export const SvnConnectModal: React.FC<SvnConnectModalProps> = ({
  open,
  initialConnectionId = "",
  onClose,
  onConnected,
  onToast,
}) => {
  const dlgRef = useRef<HTMLDialogElement | null>(null);
  const titleId = useId();

  const [status, setStatus] = useState<SvnStatusResponse | null>(null);
  const [loadingStatus, setLoadingStatus] = useState(false);
  const [selectedConnId, setSelectedConnId] = useState("");
  const [showForm, setShowForm] = useState(false);
  const [editingConnId, setEditingConnId] = useState("");

  // Form fields
  const [nameInput, setNameInput] = useState("");
  const [urlInput, setUrlInput] = useState("");
  const [userInput, setUserInput] = useState("");
  const [passInput, setPassInput] = useState("");
  const [insecureTls, setInsecureTls] = useState(true);
  const [savingConn, setSavingConn] = useState(false);
  const [deletingConnId, setDeletingConnId] = useState("");

  // Browser fields
  const [browsePath, setBrowsePath] = useState("");
  const [browseRevision, setBrowseRevision] = useState("");
  const [entries, setEntries] = useState<SvnBrowseEntry[]>([]);
  const [browsing, setBrowsing] = useState(false);
  const [browseError, setBrowseError] = useState("");
  const [customVaultName, setCustomVaultName] = useState("");
  const [connectingKey, setConnectingKey] = useState<string | null>(null);
  const [syncingVaultId, setSyncingVaultId] = useState("");
  const [disconnectingVaultId, setDisconnectingVaultId] = useState("");

  const loadDir = async (connId: string, path: string) => {
    if (!connId) return;
    setBrowsing(true);
    setBrowseError("");
    try {
      const res = await api.browseSvn({ connection_id: connId, remote_path: path });
      setBrowsePath(res.path || "");
      setBrowseRevision(res.revision || "");
      setEntries(res.entries || []);
    } catch (err) {
      setEntries([]);
      setBrowseError(err instanceof Error ? err.message : String(err));
    } finally {
      setBrowsing(false);
    }
  };

  const loadStatus = async (preferredConnId?: string) => {
    setLoadingStatus(true);
    try {
      const st = await api.getSvnStatus();
      setStatus(st);
      const conns = st.connections || [];
      if (conns.length === 0) {
        setSelectedConnId("");
        setShowForm(true);
        setEntries([]);
      } else {
        const pick =
          (preferredConnId && conns.find((c) => c.id === preferredConnId)?.id) ||
          (initialConnectionId && conns.find((c) => c.id === initialConnectionId)?.id) ||
          (selectedConnId && conns.find((c) => c.id === selectedConnId)?.id) ||
          conns[0].id;
        setSelectedConnId(pick);
        setShowForm(false);
        await loadDir(pick, "");
      }
    } catch (err) {
      onToast("error", `获取 SVN 状态失败：${err instanceof Error ? err.message : String(err)}`);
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
    } else if (dlg.open) {
      dlg.close();
    }
  }, [open, initialConnectionId]);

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

  const resetForm = (conn?: SvnConnectionItem) => {
    if (conn) {
      setEditingConnId(conn.id);
      setNameInput(conn.name);
      setUrlInput(conn.repo_url);
      setUserInput(conn.username);
      setPassInput("");
      setInsecureTls(conn.insecure_tls);
    } else {
      setEditingConnId("");
      setNameInput("");
      setUrlInput("");
      setUserInput("");
      setPassInput("");
      setInsecureTls(true);
    }
    setShowForm(true);
  };

  const handleSaveConnection = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!urlInput.trim()) {
      onToast("error", "请填写 SVN 仓库地址");
      return;
    }
    setSavingConn(true);
    try {
      const res = await api.saveSvnConnection({
        connection_id: editingConnId || undefined,
        name: nameInput.trim(),
        repo_url: urlInput.trim(),
        username: userInput.trim(),
        password: passInput,
        insecure_tls: insecureTls,
        verify: true,
      });
      setStatus(res.status);
      setShowForm(false);
      setEditingConnId("");
      setPassInput("");
      setSelectedConnId(res.connection_id);
      onToast(
        "success",
        `SVN 连接校验通过${res.revision ? `（版本 r${res.revision}）` : ""}，凭据已安全保存`,
      );
      await loadDir(res.connection_id, "");
    } catch (err) {
      onToast("error", `连接校验失败：${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSavingConn(false);
    }
  };

  const handleDeleteConnection = async (conn: SvnConnectionItem) => {
    setDeletingConnId(conn.id);
    try {
      const res = await api.deleteSvnConnection(conn.id);
      setStatus(res.status);
      onToast("info", `已删除 SVN 仓库「${conn.name}」`);
      const rest = res.status.connections || [];
      if (selectedConnId === conn.id) {
        if (rest.length > 0) {
          setSelectedConnId(rest[0].id);
          await loadDir(rest[0].id, "");
        } else {
          setSelectedConnId("");
          setEntries([]);
          setShowForm(true);
        }
      }
    } catch (err) {
      onToast("error", err instanceof Error ? err.message : String(err));
    } finally {
      setDeletingConnId("");
    }
  };

  const handleConnectPath = async (remotePath: string, suggestedLeaf?: string) => {
    if (!selectedConnId) return;
    setConnectingKey(remotePath);
    try {
      const res = await api.connectSvnPath({
        connection_id: selectedConnId,
        remote_path: remotePath,
        vault_name: customVaultName.trim() || suggestedLeaf || undefined,
        sync_now: true,
        async: true,
      });
      setCustomVaultName("");
      onToast("success", `已接入 SVN 目录「${res.name}」（只读镜像），正在后台同步文档`);
      const st = await api.getSvnStatus();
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
      const job = await api.syncSvnVault(vaultId, false);
      onToast("info", `已触发 SVN 知识库「${name}」增量同步`);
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
      const res = await api.disconnectSvnVault(vaultId);
      setStatus(res.status);
      onToast("info", `已断开 SVN 知识库「${name}」（本地已同步镜像仍保留）`);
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
  const breadcrumbs = useMemo(() => {
    const parts = browsePath.split("/").filter(Boolean);
    const items: { label: string; path: string }[] = [{ label: "仓库根目录", path: "" }];
    let acc = "";
    for (const p of parts) {
      acc = acc ? `${acc}/${p}` : p;
      items.push({ label: p, path: acc });
    }
    return items;
  }, [browsePath]);

  const isVaultConnectedForPath = (connId: string, path: string) =>
    connectedVaults.find((v) => v.connection_id === connId && (v.remote_path || "") === path);

  const curDefaultName =
    browsePath.split("/").filter(Boolean).pop() || activeConn?.name || "SVN";

  return (
    <dialog
      ref={dlgRef}
      aria-labelledby={titleId}
      {...({ closedby: "any" } as Record<string, string>)}
      onClose={() => {
        if (open) onClose();
      }}
      className="m-auto w-[min(94vw,760px)] rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-0 text-[var(--ink-primary)] shadow-2xl"
    >
      <div className="flex max-h-[88vh] flex-col">
        <div className="flex items-start justify-between gap-3 border-b border-[var(--border-subtle)] px-5 py-3.5">
          <div className="flex items-start gap-2.5">
            <span className="mt-0.5 inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-amber-500/12 text-amber-700 dark:bg-amber-500/20 dark:text-amber-300">
              <GitBranch className="h-4 w-4" />
            </span>
            <div>
              <h1 id={titleId} className="text-[15px] font-bold text-[var(--ink-primary)]">
                连接 SVN 仓库（只读增量同步）
              </h1>
              <p className="mt-0.5 text-xs text-[var(--ink-muted)]">
                直接通过 HTTP/HTTPS WebDAV 访问 Subversion，免装 svn 客户端，按目录版本号极速增量跳过未变更目录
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
          {/* Section 1: Saved SVN Repos */}
          <section className="space-y-2.5">
            <div className="flex items-center justify-between">
              <h2 className="text-[13px] font-bold text-[var(--ink-primary)]">
                已保存的 SVN 仓库 ({connections.length})
              </h2>
              <button
                type="button"
                onClick={() => resetForm()}
                className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1 text-xs font-semibold text-[var(--ink-primary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
              >
                <Plus className="h-3.5 w-3.5" /> 添加 SVN 仓库
              </button>
            </div>

            {loadingStatus && connections.length === 0 ? (
              <div className="flex items-center gap-2 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] px-4 py-3 text-[var(--ink-muted)]">
                <Loader2 className="h-3.5 w-3.5 animate-spin" /> 正在加载已保存的仓库...
              </div>
            ) : connections.length > 0 ? (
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
                          setShowForm(false);
                          void loadDir(conn.id, "");
                        }}
                        className="min-w-0 flex-1 text-left"
                      >
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="truncate font-bold text-[var(--ink-primary)]">
                            {conn.name}
                          </span>
                          {conn.last_revision && (
                            <span className="rounded bg-amber-500/15 px-1.5 py-0.5 font-mono text-[10.5px] font-semibold text-amber-800 dark:text-amber-300">
                              r{conn.last_revision}
                            </span>
                          )}
                        </div>
                        <div className="mt-0.5 truncate font-mono text-[11px] text-[var(--ink-muted)]">
                          {decodeURI(conn.repo_url)}
                        </div>
                        <div className="mt-0.5 text-[11px] text-[var(--ink-muted)]">
                          账号：{conn.username || "匿名"}
                          {conn.vault_count > 0 ? ` · 已接入 ${conn.vault_count} 个库` : ""}
                        </div>
                      </button>
                      <div className="flex shrink-0 items-center gap-1">
                        <button
                          type="button"
                          onClick={() => resetForm(conn)}
                          className="rounded px-1.5 py-1 text-[11px] font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-surface)] hover:text-[var(--accent)]"
                        >
                          编辑
                        </button>
                        <button
                          type="button"
                          disabled={deletingConnId === conn.id}
                          onClick={() => void handleDeleteConnection(conn)}
                          title="删除此仓库配置"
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
            ) : null}

            {showForm && (
              <form
                onSubmit={(e) => void handleSaveConnection(e)}
                className="space-y-3 rounded-xl border border-[var(--accent)]/40 bg-[var(--accent-soft)]/25 p-4"
              >
                <div className="flex items-center justify-between">
                  <div className="text-xs font-bold text-[var(--ink-primary)]">
                    {editingConnId ? "编辑 SVN 仓库" : "添加 SVN 仓库"}
                  </div>
                  {connections.length > 0 && (
                    <button
                      type="button"
                      onClick={() => setShowForm(false)}
                      className="text-xs text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
                    >
                      收起
                    </button>
                  )}
                </div>
                <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div className="sm:col-span-2">
                    <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                      显示名称
                    </label>
                    <input
                      value={nameInput}
                      onChange={(e) => setNameInput(e.target.value)}
                      placeholder="例如：项目文档库"
                      className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                    />
                  </div>
                  <div className="sm:col-span-2">
                    <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                      仓库地址（HTTP / HTTPS）
                    </label>
                    <input
                      value={urlInput}
                      onChange={(e) => {
                        const val = e.target.value;
                        setUrlInput(val);
                        if (!editingConnId && val.trim()) {
                          setInsecureTls(isLikelyPrivateHost(val));
                        }
                      }}
                      placeholder="例如：https://192.168.1.20:8443/svn/team/docs"
                      className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                    />
                  </div>
                  <div>
                    <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                      账号（匿名仓库可留空）
                    </label>
                    <input
                      value={userInput}
                      onChange={(e) => setUserInput(e.target.value)}
                      autoComplete="off"
                      placeholder="SVN 用户名"
                      className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                    />
                  </div>
                  <div>
                    <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                      密码{editingConnId ? "（留空保持原密码）" : ""}
                    </label>
                    <input
                      type="password"
                      value={passInput}
                      onChange={(e) => setPassInput(e.target.value)}
                      autoComplete="new-password"
                      placeholder={editingConnId ? "不修改请留空" : "SVN 密码"}
                      className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                    />
                  </div>
                </div>
                <label className="flex cursor-pointer items-center gap-2 text-xs text-[var(--ink-secondary)]">
                  <input
                    type="checkbox"
                    checked={insecureTls}
                    onChange={(e) => setInsecureTls(e.target.checked)}
                  />
                  <span>允许内网自签名 HTTPS 证书</span>
                </label>
                <div className="flex justify-end gap-2">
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
                    {savingConn ? "正在校验连接..." : "验证并保存"}
                  </button>
                </div>
              </form>
            )}
          </section>

          {/* Section 2: Repository Browser */}
          {activeConn && (
            <section className="space-y-2.5 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-3.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-1 text-xs">
                  {breadcrumbs.map((bc, idx) => (
                    <React.Fragment key={bc.path || "__root__"}>
                      {idx > 0 && <ChevronRight className="h-3 w-3 text-[var(--ink-muted)]" />}
                      <button
                        type="button"
                        onClick={() => void loadDir(activeConn.id, bc.path)}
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
                  {browseRevision && (
                    <span className="ml-1 rounded bg-amber-500/15 px-1.5 py-0.5 font-mono text-[10.5px] font-semibold text-amber-800 dark:text-amber-300">
                      r{browseRevision}
                    </span>
                  )}
                </div>
                <button
                  type="button"
                  disabled={browsing}
                  onClick={() => void loadDir(activeConn.id, browsePath)}
                  className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] px-2 py-1 text-[11px] text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] disabled:opacity-50"
                >
                  <RefreshCw className={`h-3 w-3 ${browsing ? "animate-spin" : ""}`} />
                  刷新
                </button>
              </div>

              <div className="flex flex-wrap items-center gap-2 rounded-lg bg-[var(--bg-subtle)] p-2">
                <input
                  value={customVaultName}
                  onChange={(e) => setCustomVaultName(e.target.value)}
                  placeholder={`自定义知识库名称（可选，默认使用「${curDefaultName}」）`}
                  className="min-w-[200px] flex-1 rounded-md border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1 text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                />
                <button
                  type="button"
                  disabled={connectingKey === browsePath}
                  onClick={() => void handleConnectPath(browsePath, curDefaultName)}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3 py-1.5 text-xs font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                >
                  {connectingKey === browsePath ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <Plus className="h-3.5 w-3.5" />
                  )}
                  {isVaultConnectedForPath(activeConn.id, browsePath)
                    ? "已接入当前目录"
                    : browsePath
                      ? "接入当前子目录"
                      : "接入整个仓库"}
                </button>
              </div>

              <div className="max-h-56 overflow-y-auto rounded-lg border border-[var(--border-subtle)] divide-y divide-[var(--border-subtle)]">
                {browsing ? (
                  <div className="flex items-center justify-center gap-2 py-8 text-[var(--ink-muted)]">
                    <Loader2 className="h-4 w-4 animate-spin" /> 正在读取仓库目录...
                  </div>
                ) : browseError ? (
                  <div className="px-3 py-4 text-rose-600 dark:text-rose-400">{browseError}</div>
                ) : entries.length === 0 ? (
                  <div className="py-6 text-center text-[var(--ink-muted)]">该目录为空</div>
                ) : (
                  entries.map((item) => {
                    const already = item.is_dir
                      ? isVaultConnectedForPath(activeConn.id, item.path)
                      : undefined;
                    return (
                      <div
                        key={item.path}
                        className="flex items-center justify-between gap-2 px-3 py-2 hover:bg-[var(--bg-subtle)]"
                      >
                        {item.is_dir ? (
                          <button
                            type="button"
                            onClick={() => void loadDir(activeConn.id, item.path)}
                            className="flex min-w-0 flex-1 items-center gap-2 text-left"
                          >
                            <Folder className="h-4 w-4 shrink-0 text-amber-500" />
                            <span className="truncate font-medium text-[var(--ink-primary)] hover:text-[var(--accent)]">
                              {item.name}
                            </span>
                            {item.rev && (
                              <span className="shrink-0 rounded bg-[var(--bg-muted)] px-1.5 py-0.5 font-mono text-[10px] text-[var(--ink-muted)]">
                                r{item.rev}
                              </span>
                            )}
                          </button>
                        ) : (
                          <div className="flex min-w-0 flex-1 items-center gap-2 text-[var(--ink-muted)]">
                            <FileText className="h-3.5 w-3.5 shrink-0" />
                            <span className="truncate">{item.name}</span>
                            {item.rev && (
                              <span className="shrink-0 font-mono text-[10px]">r{item.rev}</span>
                            )}
                            {item.size > 0 && (
                              <span className="shrink-0 font-mono text-[10.5px]">
                                {formatBytes(item.size)}
                              </span>
                            )}
                          </div>
                        )}
                        {item.is_dir && (
                          <button
                            type="button"
                            disabled={connectingKey === item.path}
                            onClick={() => void handleConnectPath(item.path, item.name)}
                            className={`shrink-0 rounded-md px-2.5 py-1 text-[11px] font-semibold transition-colors disabled:opacity-50 ${
                              already
                                ? "bg-emerald-500/12 text-emerald-700 dark:text-emerald-300"
                                : "border border-[var(--border-strong)] bg-[var(--bg-surface)] text-[var(--ink-primary)] hover:border-[var(--accent)] hover:text-[var(--accent)]"
                            }`}
                          >
                            {connectingKey === item.path ? "接入中..." : already ? "已接入" : "接入"}
                          </button>
                        )}
                      </div>
                    );
                  })
                )}
              </div>
            </section>
          )}

          {/* Section 3: Connected SVN Vaults */}
          {connectedVaults.length > 0 && (
            <section className="space-y-2">
              <h2 className="text-[13px] font-bold text-[var(--ink-primary)]">
                已接入的 SVN 知识库 ({connectedVaults.length})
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
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="truncate font-semibold text-[var(--ink-primary)]">
                            {v.name}
                          </span>
                          {v.revision && (
                            <span className="rounded bg-amber-500/15 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-amber-800 dark:text-amber-300">
                              r{v.revision}
                            </span>
                          )}
                        </div>
                        <div className="truncate font-mono text-[11px] text-[var(--ink-muted)]">
                          {conn?.name || v.connection_id} · /{v.remote_path}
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
        </div>

        <div className="border-t border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-5 py-2.5 text-[11px] text-[var(--ink-muted)]">
          仅只读拉取文档类文件（PDF/Office/Markdown 等，单文件上限 50MB）；建议对大型项目总库按子项目目录分别接入，同步更快且检索更精准。
        </div>
      </div>
    </dialog>
  );
};
