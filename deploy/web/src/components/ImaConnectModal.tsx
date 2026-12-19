import React, { useEffect, useRef, useState } from "react";
import {
  Check,
  CloudDownload,
  ExternalLink,
  KeyRound,
  Loader2,
  RefreshCw,
  ShieldCheck,
  Trash2,
  X,
} from "lucide-react";
import { api } from "../api/client";
import { isTauriRuntime, openImaAuthWindow } from "../platform/adapter";
import type { AsyncJobRecord, ImaKbItem, ImaStatusResponse } from "../types";
import { parseImaClipboardCredentials } from "../utils/imaCredentials";

interface ImaConnectModalProps {
  open: boolean;
  onClose: () => void;
  onConnected: (vaultId: string, syncJob?: AsyncJobRecord | null) => void;
  onToast: (kind: "success" | "error" | "info", msg: string) => void;
}

export const ImaConnectModal: React.FC<ImaConnectModalProps> = ({
  open,
  onClose,
  onConnected,
  onToast,
}) => {
  const dlgRef = useRef<HTMLDialogElement | null>(null);
  const unlistenRef = useRef<(() => void) | null>(null);

  const [status, setStatus] = useState<ImaStatusResponse | null>(null);
  const [kbs, setKbs] = useState<ImaKbItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [loadingKbs, setLoadingKbs] = useState(false);
  const [savingCreds, setSavingCreds] = useState(false);
  const [connectingKbId, setConnectingKbId] = useState("");
  const [syncingVaultId, setSyncingVaultId] = useState("");
  const [disconnectingVaultId, setDisconnectingVaultId] = useState("");

  const [clientId, setClientId] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [showManualForm, setShowManualForm] = useState(false);

  const loadStatusAndKbs = async () => {
    setLoading(true);
    try {
      const st = await api.getImaStatus();
      setStatus(st);
      if (st.has_credentials) {
        setShowManualForm(false);
        setLoadingKbs(true);
        try {
          const res = await api.listImaKbs();
          setKbs(res.kbs || []);
        } catch (err) {
          onToast("error", `拉取 ima 知识库列表失败：${(err as Error).message}`);
        } finally {
          setLoadingKbs(false);
        }
      } else {
        setKbs([]);
        setShowManualForm(true);
      }
    } catch (err) {
      onToast("error", `获取 ima 状态失败：${(err as Error).message}`);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    const dlg = dlgRef.current;
    if (!dlg) return;
    if (open) {
      if (!dlg.open) dlg.showModal();
      void loadStatusAndKbs();
    } else {
      if (dlg.open) dlg.close();
      if (unlistenRef.current) {
        unlistenRef.current();
        unlistenRef.current = null;
      }
    }
  }, [open]);

  useEffect(() => {
    return () => {
      if (unlistenRef.current) {
        unlistenRef.current();
        unlistenRef.current = null;
      }
    };
  }, []);

  const handleSaveCredentials = async (cid: string, key: string) => {
    const cleanCid = cid.trim();
    const cleanKey = key.trim();
    if (!cleanCid || !cleanKey) {
      onToast("error", "请填写完整的 Client ID 与 API Key");
      return;
    }
    setSavingCreds(true);
    try {
      const res = await api.saveImaCredentials({
        client_id: cleanCid,
        api_key: cleanKey,
        verify: true,
      });
      setStatus(res);
      setClientId("");
      setApiKey("");
      setShowManualForm(false);
      onToast("success", "腾讯 ima 凭证校验成功并已安全保存（0600 权限）");
      if (Array.isArray(res.kbs)) {
        setKbs(res.kbs);
      } else {
        const listRes = await api.listImaKbs();
        setKbs(listRes.kbs || []);
      }
    } catch (err) {
      onToast("error", `ima 凭证校验失败：${(err as Error).message}`);
    } finally {
      setSavingCreds(false);
    }
  };

  const handleCredentialPaste = (e: React.ClipboardEvent<HTMLInputElement>) => {
    const raw = e.clipboardData.getData("text/plain");
    const parsed = parseImaClipboardCredentials(raw);
    if (!parsed) return;
    e.preventDefault();
    if (parsed.clientId) setClientId(parsed.clientId);
    if (parsed.apiKey) setApiKey(parsed.apiKey);
    if (parsed.clientId && parsed.apiKey) {
      onToast("info", "已自动识别并填入 Client ID 与 API Key");
    }
  };

  const handleOpenAuthLogin = async () => {
    try {
      if (unlistenRef.current) {
        unlistenRef.current();
        unlistenRef.current = null;
      }
      const res = await openImaAuthWindow((creds) => {
        setClientId(creds.clientId);
        setApiKey(creds.apiKey);
        onToast("info", "已从 ima 登录窗口捕获凭证，正在自动校验保存...");
        void handleSaveCredentials(creds.clientId, creds.apiKey);
      });
      unlistenRef.current = res.unlisten;
      if (res.mode === "desktop") {
        onToast(
          "info",
          "已打开 ima 引导窗口：点击「获取API Key」将唤起腾讯 ima 客户端生成密钥，复制后粘贴到右侧助手或下方任意输入框即可自动填入",
        );
      } else {
        onToast("info", "已在新标签页打开 ima 开发者页面，复制 Client ID 与 API Key 后粘贴到下方");
        setShowManualForm(true);
      }
    } catch (err) {
      onToast("error", `打开 ima 登录窗口失败：${(err as Error).message}`);
    }
  };

  const handleClearCredentials = async () => {
    try {
      const res = await api.clearImaCredentials();
      setStatus(res);
      setKbs([]);
      setShowManualForm(true);
      onToast("info", "已清除本地保存的 ima API 凭证（已同步的本地知识库镜像仍保留）");
    } catch (err) {
      onToast("error", (err as Error).message);
    }
  };

  const handleConnectKb = async (kb: ImaKbItem) => {
    setConnectingKbId(kb.kb_id);
    try {
      const res = await api.connectImaKb({
        kb_id: kb.kb_id,
        kb_name: kb.name,
        sync_now: true,
        async: true,
      });
      onToast("success", `已接入 ima 知识库「${res.name}」（只读镜像），正在后台同步文档与索引`);
      await loadStatusAndKbs();
      onConnected(res.vault_id, res.job || null);
    } catch (err) {
      onToast("error", `接入失败：${(err as Error).message}`);
    } finally {
      setConnectingKbId("");
    }
  };

  const handleSyncConnectedVault = async (vaultId: string, kbName: string) => {
    setSyncingVaultId(vaultId);
    try {
      const job = await api.syncImaVault(vaultId, false);
      onToast("info", `已触发 ima 知识库「${kbName}」增量同步`);
      onConnected(vaultId, job || null);
    } catch (err) {
      onToast("error", `触发同步失败：${(err as Error).message}`);
    } finally {
      setSyncingVaultId("");
    }
  };

  const handleDisconnectVault = async (vaultId: string, kbName: string) => {
    if (!vaultId) return;
    setDisconnectingVaultId(vaultId);
    try {
      await api.disconnectIma({ vault_id: vaultId, clear_credentials: false });
      onToast("info", `已断开 ima 知识库「${kbName}」同步绑定`);
      await loadStatusAndKbs();
      onConnected("");
    } catch (err) {
      onToast("error", `断开失败：${(err as Error).message}`);
    } finally {
      setDisconnectingVaultId("");
    }
  };

  return (
    <dialog
      ref={dlgRef}
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
      onClick={(e) => {
        if (e.target === dlgRef.current) onClose();
      }}
      className="m-auto w-[min(94vw,620px)] rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-0 text-[var(--ink-primary)] shadow-2xl backdrop:bg-black/45"
    >
      <div className="flex items-center justify-between border-b border-[var(--border-subtle)] px-5 py-3.5">
        <div className="flex items-center gap-2 text-sm font-bold">
          <CloudDownload className="h-4 w-4 text-[var(--accent)]" />
          <span>连接腾讯 ima（只读同步源）</span>
        </div>
        <button
          type="button"
          onClick={onClose}
          className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
        >
          <X className="h-4 w-4" />
        </button>
      </div>

      <div className="max-h-[75vh] space-y-4 overflow-y-auto p-5 text-xs">
        <div className="rounded-xl border border-sky-200 bg-sky-50/70 px-3.5 py-2.5 leading-relaxed text-sky-900 dark:border-sky-800 dark:bg-sky-950/35 dark:text-sky-200">
          微信里用 ima 收藏的公众号文章、笔记与文档，可通过官方 OpenAPI 增量只读同步到本地托管库，自动接入跨库智能问答与 MCP，不会修改你的 ima 云端数据。
        </div>

        {/* Step 1: Credentials & Client Login */}
        <div className="space-y-3 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 font-bold text-[var(--ink-primary)]">
              <KeyRound className="h-3.5 w-3.5 text-[var(--accent)]" />
              <span>第一步：授权与 API 凭证</span>
              {status?.has_credentials && (
                <span className="inline-flex items-center gap-1 rounded-md bg-emerald-100 px-2 py-0.5 text-[11px] font-semibold text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300">
                  <ShieldCheck className="h-3 w-3" /> 已绑定
                </span>
              )}
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => void handleOpenAuthLogin()}
                className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3 py-1.5 font-semibold text-white hover:bg-[var(--accent-hover)]"
              >
                <ExternalLink className="h-3.5 w-3.5" />
                {isTauriRuntime() ? "客户端内登录获取密钥" : "打开 ima 开发者页面"}
              </button>
              {status?.has_credentials && (
                <button
                  type="button"
                  onClick={() => setShowManualForm((v) => !v)}
                  className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                >
                  {showManualForm ? "收起更换" : "更换密钥"}
                </button>
              )}
            </div>
          </div>

          {status?.has_credentials && !showManualForm && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] px-3 py-2 font-mono text-[11px] text-[var(--ink-secondary)]">
              <div className="space-x-3">
                <span>Client ID: {status.client_id_masked}</span>
                <span>API Key: {status.api_key_masked}</span>
              </div>
              <button
                type="button"
                onClick={() => void handleClearCredentials()}
                className="inline-flex items-center gap-1 font-sans text-rose-600 hover:underline dark:text-rose-400"
              >
                <Trash2 className="h-3 w-3" /> 清除凭证
              </button>
            </div>
          )}

          {showManualForm && (
            <div className="space-y-2.5 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] p-3">
              <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                <label className="block space-y-1">
                  <span className="block font-semibold text-[var(--ink-secondary)]">Client ID</span>
                  <input
                    type="text"
                    value={clientId}
                    onChange={(e) => setClientId(e.target.value)}
                    onPaste={handleCredentialPaste}
                    placeholder="粘贴 ima-openapi-clientid 或「一键复制」全文"
                    className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2.5 py-1.5 font-mono text-xs"
                  />
                </label>
                <label className="block space-y-1">
                  <span className="block font-semibold text-[var(--ink-secondary)]">API Key</span>
                  <input
                    type="password"
                    value={apiKey}
                    onChange={(e) => setApiKey(e.target.value)}
                    onPaste={handleCredentialPaste}
                    placeholder="粘贴 ima-openapi-apikey 或「一键复制」全文"
                    className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] px-2.5 py-1.5 font-mono text-xs"
                  />
                </label>
              </div>
              <div className="flex items-center justify-between gap-2 pt-1">
                <span className="text-[11px] text-[var(--ink-muted)]">
                  在腾讯 ima 客户端点击「一键复制」后，粘贴到任意输入框即可自动拆分填入；仅保存至本机 0600 权限文件
                </span>
                <button
                  type="button"
                  disabled={savingCreds || !clientId.trim() || !apiKey.trim()}
                  onClick={() => void handleSaveCredentials(clientId, apiKey)}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3.5 py-1.5 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                >
                  {savingCreds ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Check className="h-3.5 w-3.5" />}
                  {savingCreds ? "校验中..." : "校验并保存"}
                </button>
              </div>
            </div>
          )}
        </div>

        {/* Step 2: Select & Sync ima Knowledge Bases */}
        {status?.has_credentials && (
          <div className="space-y-2.5 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4">
            <div className="flex items-center justify-between">
              <span className="font-bold text-[var(--ink-primary)]">
                第二步：选择要同步到本地的 ima 知识库
              </span>
              <button
                type="button"
                disabled={loadingKbs}
                onClick={() => void loadStatusAndKbs()}
                className="inline-flex items-center gap-1 rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
              >
                <RefreshCw className={`h-3 w-3 ${loadingKbs ? "animate-spin" : ""}`} />
                刷新列表
              </button>
            </div>

            {loading || loadingKbs ? (
              <div className="flex items-center justify-center gap-2 py-8 text-[var(--ink-muted)]">
                <Loader2 className="h-4 w-4 animate-spin" />
                <span>正在拉取 ima 知识库列表...</span>
              </div>
            ) : kbs.length === 0 ? (
              <div className="rounded-xl border border-dashed border-[var(--border-default)] bg-[var(--bg-surface)] px-4 py-6 text-center text-[var(--ink-muted)]">
                暂未查询到可同步的 ima 知识库，请确认已在 ima 中创建或加入知识库。
              </div>
            ) : (
              <div className="space-y-2">
                {kbs.map((kb) => {
                  const isLinked = Boolean(kb.connected_vault_id);
                  return (
                    <div
                      key={kb.kb_id}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] px-3.5 py-2.5"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-1.5 font-semibold text-[var(--ink-primary)]">
                          <span className="truncate">{kb.name}</span>
                          {kb.is_shared && (
                            <span className="rounded bg-cyan-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-cyan-700 dark:text-cyan-300">
                              共享库
                            </span>
                          )}
                          {isLinked && (
                            <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-700 dark:text-emerald-300">
                              已接入 ({kb.connected_vault_id})
                            </span>
                          )}
                        </div>
                        <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[11px] text-[var(--ink-muted)]">
                          <span>约 {kb.knowledge_count} 条内容</span>
                          {kb.description && <span className="truncate">· {kb.description}</span>}
                        </div>
                      </div>
                      {isLinked ? (
                        <div className="flex shrink-0 items-center gap-1.5">
                          <button
                            type="button"
                            disabled={syncingVaultId === kb.connected_vault_id}
                            onClick={() => void handleSyncConnectedVault(kb.connected_vault_id || "", kb.name)}
                            className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] px-3 py-1.5 font-semibold text-[var(--ink-primary)] hover:border-[var(--accent)] hover:text-[var(--accent)] disabled:opacity-50"
                          >
                            <RefreshCw className={`h-3 w-3 ${syncingVaultId === kb.connected_vault_id ? "animate-spin" : ""}`} />
                            立即同步
                          </button>
                          <button
                            type="button"
                            disabled={disconnectingVaultId === kb.connected_vault_id}
                            onClick={() => void handleDisconnectVault(kb.connected_vault_id || "", kb.name)}
                            className="inline-flex items-center gap-1 rounded-lg border border-rose-200 bg-rose-50/70 px-2.5 py-1.5 font-medium text-rose-700 hover:bg-rose-100 disabled:opacity-50 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300"
                          >
                            断开
                          </button>
                        </div>
                      ) : (
                        <button
                          type="button"
                          disabled={connectingKbId === kb.kb_id}
                          onClick={() => void handleConnectKb(kb)}
                          className="inline-flex shrink-0 items-center gap-1 rounded-lg bg-[var(--accent)] px-3 py-1.5 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                        >
                          {connectingKbId === kb.kb_id ? (
                            <Loader2 className="h-3 w-3 animate-spin" />
                          ) : (
                            <CloudDownload className="h-3 w-3" />
                          )}
                          接入并同步
                        </button>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        )}
      </div>

      <div className="flex items-center justify-end border-t border-[var(--border-subtle)] px-5 py-3">
        <button
          type="button"
          onClick={onClose}
          className="rounded-lg px-3.5 py-1.5 text-xs font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]"
        >
          完成
        </button>
      </div>
    </dialog>
  );
};
