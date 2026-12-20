import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  BookOpen,
  Check,
  Clock,
  CloudDownload,
  Copy,
  ExternalLink,
  Loader2,
  LogOut,
  Mic,
  QrCode,
  RefreshCw,
  ShieldCheck,
  X,
} from "lucide-react";
import { api } from "../api/client";
import { copyToClipboard } from "../platform/adapter";
import type {
  AsyncJobRecord,
  DingTalkLoginStatusResponse,
  DingTalkMinutesPreviewResponse,
  DingTalkStatusResponse,
  DingTalkSyncInterval,
  DingTalkWikiSpace,
} from "../types";

const DINGTALK_SYNC_INTERVALS: { id: DingTalkSyncInterval; label: string }[] = [
  { id: "off", label: "关闭" },
  { id: "1h", label: "1 小时" },
  { id: "1d", label: "1 天" },
  { id: "1w", label: "1 周" },
  { id: "1m", label: "1 月" },
];

function formatSyncTime(iso?: string): string {
  if (!iso) return "尚未执行";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

interface DingTalkConnectModalProps {
  open: boolean;
  initialTab?: "account" | "wiki" | "minutes";
  onClose: () => void;
  onConnected?: (vaultId: string, syncJob?: AsyncJobRecord | null) => void;
  onAuthChanged?: () => void;
  onToast: (kind: "success" | "error" | "info", msg: string) => void;
}

export const DingTalkConnectModal: React.FC<DingTalkConnectModalProps> = ({
  open,
  initialTab = "account",
  onClose,
  onConnected,
  onAuthChanged,
  onToast,
}) => {
  const dlgRef = useRef<HTMLDialogElement | null>(null);
  const pollRef = useRef<number | null>(null);
  const activeSessionRef = useRef<string>("");
  const wikiLoadedForOpenRef = useRef(false);

  const [tab, setTab] = useState<"account" | "wiki" | "minutes">(initialTab);
  const [status, setStatus] = useState<DingTalkStatusResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [installing, setInstalling] = useState(false);
  const [loginSess, setLoginSess] = useState<DingTalkLoginStatusResponse | null>(null);
  const [startingLogin, setStartingLogin] = useState(false);
  const [intlMode, setIntlMode] = useState(false);

  const [wikiScope, setWikiScope] = useState<"org" | "my" | "all">("all");
  const [wikis, setWikis] = useState<DingTalkWikiSpace[]>([]);
  const [wikiMap, setWikiMap] = useState<Record<string, string>>({});
  const [loadingWikis, setLoadingWikis] = useState(false);
  const [connectingId, setConnectingId] = useState("");
  const [disconnectingId, setDisconnectingId] = useState("");

  const [minScope, setMinScope] = useState<"mine" | "shared" | "all">("all");
  const [minDays, setMinDays] = useState(30);
  const [minTagId, setMinTagId] = useState("");
  const [minName, setMinName] = useState("");
  const [minPreview, setMinPreview] = useState<DingTalkMinutesPreviewResponse | null>(null);
  const [loadingMin, setLoadingMin] = useState(false);
  const [connectingMin, setConnectingMin] = useState(false);
  const [savingSchedule, setSavingSchedule] = useState(false);
  const [triggeringAll, setTriggeringAll] = useState(false);

  const clearPoll = useCallback(() => {
    if (pollRef.current !== null) {
      window.clearInterval(pollRef.current);
      pollRef.current = null;
    }
  }, []);

  const cancelActiveSession = useCallback(() => {
    clearPoll();
    const sid = activeSessionRef.current;
    if (sid) {
      activeSessionRef.current = "";
      void api.cancelDingTalkLogin(sid).catch(() => undefined);
    }
  }, [clearPoll]);

  const buildWikiMapFromStatus = useCallback((st: DingTalkStatusResponse): Record<string, string> => {
    const next: Record<string, string> = {};
    for (const v of st.connected_vaults || []) {
      if (v.source_type === "dingtalk_wiki" && v.target_id && v.vault_id) {
        next[v.target_id] = v.vault_id;
      }
    }
    return next;
  }, []);

  const loadStatus = useCallback(async () => {
    setLoading(true);
    try {
      const st = await api.getDingTalkStatus();
      setStatus(st);
      setWikiMap(buildWikiMapFromStatus(st));
      return st;
    } catch (err) {
      onToast("error", `获取钉钉状态失败：${(err as Error).message}`);
      return null;
    } finally {
      setLoading(false);
    }
  }, [buildWikiMapFromStatus, onToast]);

  const loadWikis = useCallback(
    async (scope: "org" | "my" | "all") => {
      setLoadingWikis(true);
      try {
        const res = await api.listDingTalkWikis(scope);
        setWikis(res.spaces || []);
        setWikiMap(res.connected_map || {});
        wikiLoadedForOpenRef.current = true;
      } catch (err) {
        onToast("error", `读取钉钉知识库失败：${(err as Error).message}`);
      } finally {
        setLoadingWikis(false);
      }
    },
    [onToast],
  );

  const loadMinutesPreview = useCallback(
    async (scope: "mine" | "shared" | "all", days: number, tagId: string) => {
      setLoadingMin(true);
      try {
        const res = await api.previewDingTalkMinutes({ scope, days, tag_id: tagId });
        setMinPreview(res);
      } catch (err) {
        onToast("error", `预览 AI 听记失败：${(err as Error).message}`);
      } finally {
        setLoadingMin(false);
      }
    },
    [onToast],
  );

  useEffect(() => {
    const dlg = dlgRef.current;
    if (!dlg) return;
    if (open) {
      wikiLoadedForOpenRef.current = false;
      setMinPreview(null);
      setTab(initialTab);
      if (!dlg.open) dlg.showModal();
      void loadStatus().then((st) => {
        if (st?.authenticated && st.active_profile) {
          if (initialTab === "wiki") void loadWikis("all");
          if (initialTab === "minutes") void loadMinutesPreview("all", 30, "");
        }
      });
    } else {
      wikiLoadedForOpenRef.current = false;
      cancelActiveSession();
      setLoginSess(null);
      if (dlg.open) dlg.close();
    }
  }, [open, initialTab, loadStatus, loadWikis, loadMinutesPreview, cancelActiveSession]);

  useEffect(() => {
    return () => {
      cancelActiveSession();
    };
  }, [cancelActiveSession]);

  const handleInstall = async () => {
    setInstalling(true);
    try {
      const res = await api.installDingTalkCli(false);
      onToast("success", `dws-cli 已就绪（${res.bin_version || "已验证"}）`);
      await loadStatus();
    } catch (err) {
      onToast("error", `安装 dws-cli 失败：${(err as Error).message}`);
    } finally {
      setInstalling(false);
    }
  };

  const handleStartLogin = async (mode: "device" | "loopback") => {
    cancelActiveSession();
    setStartingLogin(true);
    try {
      const res = await api.startDingTalkLogin({ mode, intl: intlMode, lang: "zh" });
      setLoginSess(res);
      activeSessionRef.current = res.session_id;
      if (res.state === "STARTING" || res.state === "WAITING_SCAN") {
        pollRef.current = window.setInterval(async () => {
          const sid = activeSessionRef.current;
          if (!sid) return;
          try {
            const nxt = await api.getDingTalkLoginStatus(sid);
            setLoginSess(nxt);
            if (nxt.state === "AUTHENTICATED") {
              clearPoll();
              activeSessionRef.current = "";
              onToast("success", nxt.needs_profile_pick ? "扫码成功，请选择默认组织账号" : "钉钉扫码登录成功");
              await loadStatus();
              onAuthChanged?.();
            } else if (nxt.state === "PAT_PENDING") {
              clearPoll();
              activeSessionRef.current = "";
              onToast("info", "登录已成功，请继续确认数据访问权限");
              await loadStatus();
              onAuthChanged?.();
            } else if (["EXPIRED", "CANCELLED", "FAILED"].includes(nxt.state)) {
              clearPoll();
              activeSessionRef.current = "";
            }
          } catch {
            clearPoll();
          }
        }, 1800);
      }
    } catch (err) {
      onToast("error", `发起扫码登录失败：${(err as Error).message}`);
    } finally {
      setStartingLogin(false);
    }
  };

  const handleSelectProfile = async (profile: string) => {
    try {
      const res = await api.setDingTalkProfile(profile);
      onToast("success", `已切换组织：${res.corp_name || res.active_profile}`);
      await loadStatus();
      onAuthChanged?.();
    } catch (err) {
      onToast("error", `切换组织失败：${(err as Error).message}`);
    }
  };

  const handleLogout = async () => {
    try {
      await api.logoutDingTalk({ all: true });
      setLoginSess(null);
      setWikis([]);
      setMinPreview(null);
      onToast("info", "已退出钉钉登录");
      await loadStatus();
      onAuthChanged?.();
    } catch (err) {
      onToast("error", `退出失败：${(err as Error).message}`);
    }
  };

  const handleChangeSchedule = async (next: DingTalkSyncInterval) => {
    if (savingSchedule || status?.auto_sync_interval === next) return;
    setSavingSchedule(true);
    try {
      const res = await api.setDingTalkSchedule(next);
      setStatus(res.status);
      const label = DINGTALK_SYNC_INTERVALS.find((o) => o.id === next)?.label || next;
      onToast(
        "success",
        next === "off" ? "已关闭钉钉定时同步" : `已设置钉钉定时增量同步：每 ${label}`,
      );
    } catch (err) {
      onToast("error", `设置定时周期失败：${(err as Error).message}`);
    } finally {
      setSavingSchedule(false);
    }
  };

  const handleSyncAllNow = async () => {
    if (triggeringAll || status?.auto_sync_running) return;
    setTriggeringAll(true);
    try {
      const res = await api.syncAllDingTalkVaults(false);
      setStatus(res.status);
      if (res.vault_count === 0) {
        onToast("info", "当前尚未接入任何钉钉知识库或听记");
      } else if (res.already_running) {
        onToast("info", "定时巡检正在后台串行运行中");
      } else {
        onToast("success", `已启动后台串行增量同步（共 ${res.vault_count} 个钉钉库）`);
      }
    } catch (err) {
      onToast("error", `触发全部同步失败：${(err as Error).message}`);
    } finally {
      setTriggeringAll(false);
    }
  };

  const currentSchedule: DingTalkSyncInterval = status?.auto_sync_interval || "1d";
  const renderScheduleCard = (compact = false) => {
    if (!status?.authenticated) return null;
    const vaultCount = status.connected_vaults?.length || 0;
    return (
      <div
        className={`rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] ${
          compact ? "space-y-2 px-3 py-2.5" : "space-y-2.5 px-3.5 py-3"
        }`}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 font-semibold text-[var(--ink-primary)]">
            <Clock className="h-3.5 w-3.5 text-[var(--accent)]" />
            <span>定时增量同步</span>
            <span className="font-normal text-[11px] text-[var(--ink-muted)]">
              （{vaultCount} 个已接入库 · 后台串行）
            </span>
          </div>
          <button
            type="button"
            disabled={vaultCount === 0 || Boolean(status.auto_sync_running) || triggeringAll}
            onClick={() => void handleSyncAllNow()}
            className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1 text-[11px] font-medium hover:border-[var(--accent)] disabled:opacity-50"
          >
            <RefreshCw
              className={`h-3 w-3 ${status.auto_sync_running || triggeringAll ? "animate-spin" : ""}`}
            />
            {status.auto_sync_running ? "巡检中..." : "立即同步全部"}
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {DINGTALK_SYNC_INTERVALS.map((opt) => {
            const active = currentSchedule === opt.id;
            return (
              <button
                key={opt.id}
                type="button"
                disabled={savingSchedule}
                onClick={() => void handleChangeSchedule(opt.id)}
                className={`rounded-lg border px-2.5 py-1 text-[11px] font-medium transition-colors disabled:opacity-50 ${
                  active
                    ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                    : "border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-secondary)] hover:border-[var(--border-strong)] hover:text-[var(--ink-primary)]"
                }`}
              >
                {opt.label}
              </button>
            );
          })}
        </div>

        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-[var(--ink-muted)]">
          <span>上次巡检：{formatSyncTime(status.auto_sync_last_run_at)}</span>
          <span>
            下次计划：
            {status.auto_sync_running
              ? "正在执行..."
              : currentSchedule === "off"
                ? "已关闭"
                : vaultCount === 0
                  ? "接入知识库后生效"
                  : formatSyncTime(status.auto_sync_next_run_at)}
          </span>
        </div>

        {status.auto_sync_last_error && (
          <div className="rounded-lg border border-rose-200 bg-rose-50/70 px-2.5 py-1.5 text-[11px] text-rose-700 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300">
            最近异常：{status.auto_sync_last_error}
          </div>
        )}
      </div>
    );
  };

  const handleConnectWiki = async (sp: DingTalkWikiSpace) => {
    setConnectingId(sp.workspace_id);
    try {
      const res = await api.connectDingTalkSource({
        source_type: "dingtalk_wiki",
        target_id: sp.workspace_id,
        name: sp.name,
        sync_now: true,
        async: true,
      });
      onToast("success", res.created ? `已接入「${sp.name}」，正在后台增量同步` : `「${sp.name}」已在同步中`);
      setWikiMap((prev) => ({ ...prev, [sp.workspace_id]: res.vault_id }));
      onConnected?.(res.vault_id, res.job || null);
    } catch (err) {
      onToast("error", `接入知识库失败：${(err as Error).message}`);
    } finally {
      setConnectingId("");
    }
  };

  const handleDisconnectWiki = async (sp: DingTalkWikiSpace, vaultId: string) => {
    setDisconnectingId(sp.workspace_id);
    try {
      await api.disconnectDingTalk({ vault_id: vaultId, logout: false });
      setWikiMap((prev) => {
        const nxt = { ...prev };
        delete nxt[sp.workspace_id];
        return nxt;
      });
      onToast("info", `已断开钉钉知识库「${sp.name}」`);
      await loadStatus();
      onAuthChanged?.();
      onConnected?.("", null);
    } catch (err) {
      onToast("error", `断开知识库失败：${(err as Error).message}`);
    } finally {
      setDisconnectingId("");
    }
  };

  const handleConnectMinutes = async () => {
    setConnectingMin(true);
    try {
      const tid = `${minScope}:${minTagId || `days-${minDays}`}`;
      const label = minName.trim() || `钉钉听记（近${minDays}天）`;
      const res = await api.connectDingTalkSource({
        source_type: "dingtalk_minutes",
        target_id: tid,
        name: label,
        filter: { scope: minScope, days: minDays, tag_id: minTagId },
        sync_now: true,
        async: true,
      });
      onToast("success", `已创建「${res.name}」，正在后台拉取文本纪要`);
      onConnected?.(res.vault_id, res.job || null);
      onClose();
    } catch (err) {
      onToast("error", `创建听记同步库失败：${(err as Error).message}`);
    } finally {
      setConnectingMin(false);
    }
  };

  const switchTab = (next: "account" | "wiki" | "minutes") => {
    setTab(next);
    if (status?.authenticated && status.active_profile) {
      if (next === "wiki" && !wikiLoadedForOpenRef.current) void loadWikis(wikiScope);
      if (next === "minutes" && !minPreview) void loadMinutesPreview(minScope, minDays, minTagId);
    }
  };

  return (
    <dialog
      ref={dlgRef}
      onClose={() => {
        cancelActiveSession();
        onClose();
      }}
      className="m-auto w-full max-w-2xl rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-0 text-[var(--ink-primary)] shadow-2xl backdrop:bg-black/45"
    >
      <div className="flex items-center justify-between border-b border-[var(--border-default)] px-5 py-3.5">
        <div className="flex items-center gap-2">
          <QrCode className="h-4 w-4 text-sky-600 dark:text-sky-400" />
          <div>
            <h3 className="text-sm font-bold">连接钉钉（只读）</h3>
            <p className="text-[11px] text-[var(--ink-muted)]">
              扫码后支持问答页实时查消息，以及将钉钉知识库与 AI 听记增量同步为敏感本地库
            </p>
          </div>
        </div>
        <button
          type="button"
          onClick={onClose}
          className="rounded-lg p-1.5 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
        >
          <X className="h-4 w-4" />
        </button>
      </div>

      <div className="flex gap-1 border-b border-[var(--border-default)] px-5 pt-2">
        {(
          [
            { id: "account", label: "账号连接", icon: QrCode },
            { id: "wiki", label: "同步知识库", icon: BookOpen },
            { id: "minutes", label: "同步 AI 听记", icon: Mic },
          ] as const
        ).map(({ id, label, icon: Icon }) => (
          <button
            key={id}
            type="button"
            onClick={() => switchTab(id)}
            className={`inline-flex items-center gap-1.5 border-b-2 px-3 py-2 text-xs font-semibold transition-colors ${
              tab === id
                ? "border-[var(--accent)] text-[var(--accent)]"
                : "border-transparent text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
            }`}
          >
            <Icon className="h-3.5 w-3.5" />
            {label}
          </button>
        ))}
      </div>

      <div className="max-h-[68vh] overflow-y-auto p-5 text-xs">
        {loading && !status ? (
          <div className="flex items-center justify-center gap-2 py-10 text-[var(--ink-muted)]">
            <Loader2 className="h-4 w-4 animate-spin" /> 正在检测钉钉连接状态...
          </div>
        ) : tab === "account" ? (
          <div className="space-y-4">
            <div className="flex items-center gap-2 rounded-xl border border-emerald-500/25 bg-emerald-500/8 px-3 py-2 text-[11px] text-emerald-700 dark:text-emerald-300">
              <ShieldCheck className="h-4 w-4 shrink-0" />
              <span>隔离目录存放登录态，严格只读白名单，永不向任何群聊或个人外发消息。</span>
            </div>

            {!status?.bin_installed ? (
              <div className="space-y-3 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4">
                <div className="font-semibold">尚未检测到 dws-cli</div>
                <p className="text-[var(--ink-muted)]">
                  为保持安装包轻量化，dws-cli（约 48 MB）不会随安装包预装；点击下方按钮即可按需下载并校验 SHA-256。
                </p>
                <button
                  type="button"
                  disabled={installing}
                  onClick={() => void handleInstall()}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3.5 py-2 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                >
                  {installing ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <CloudDownload className="h-3.5 w-3.5" />}
                  {installing ? "正在下载校验..." : "安装 dws-cli"}
                </button>
              </div>
            ) : (
              <>
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] px-3.5 py-2.5">
                  <div className="space-y-0.5">
                    <div className="font-semibold">
                      {status.authenticated
                        ? `已连接：${status.active_corp_name || "未选定组织"} ${status.active_user_name ? `(${status.active_user_name})` : ""}`
                        : "已安装 dws-cli，尚未扫码登录"}
                    </div>
                    <div className="font-mono text-[11px] text-[var(--ink-muted)]">
                      {status.bin_version || "unknown"} · {status.is_remote_client ? "远程访问（强制设备流二维码）" : "本机访问"}
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() => void loadStatus()}
                      className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[11px] font-medium hover:border-[var(--accent)]"
                    >
                      <RefreshCw className="h-3 w-3" /> 刷新
                    </button>
                    {status.authenticated && (
                      <button
                        type="button"
                        onClick={() => void handleLogout()}
                        className="inline-flex items-center gap-1 rounded-lg border border-rose-300 bg-rose-50 px-2.5 py-1.5 text-[11px] font-medium text-rose-700 hover:bg-rose-100 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300"
                      >
                        <LogOut className="h-3 w-3" /> 退出
                      </button>
                    )}
                  </div>
                </div>

                {renderScheduleCard(false)}

                {status.profiles.length > 0 && (
                  <div className="space-y-1.5">
                    <div className="font-semibold text-[var(--ink-secondary)]">
                      选择当前组织账号{status.needs_profile_pick ? "（存在多账号，请显式选定）" : ""}
                    </div>
                    <div className="space-y-1.5">
                      {status.profiles.map((p) => {
                        const active = p.profile === status.active_profile;
                        return (
                          <button
                            key={p.profile}
                            type="button"
                            onClick={() => void handleSelectProfile(p.profile)}
                            className={`flex w-full items-center justify-between rounded-xl border px-3 py-2 text-left transition-colors ${
                              active
                                ? "border-[var(--accent)] bg-[var(--accent-soft)]"
                                : "border-[var(--border-default)] hover:border-[var(--border-strong)]"
                            }`}
                          >
                            <div>
                              <div className="font-semibold">{p.corp_name || p.corp_id}</div>
                              <div className="text-[11px] text-[var(--ink-muted)]">
                                {p.user_name || p.user_id} · {p.region}
                              </div>
                            </div>
                            {active && <Check className="h-4 w-4 text-[var(--accent)]" />}
                          </button>
                        );
                      })}
                    </div>
                  </div>
                )}

                <div className="space-y-3 rounded-xl border border-[var(--border-default)] p-4">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <label className="inline-flex items-center gap-1.5 text-[11px] text-[var(--ink-secondary)]">
                      <input
                        type="checkbox"
                        checked={intlMode}
                        onChange={(e) => setIntlMode(e.target.checked)}
                      />
                      使用钉钉国际版 (.io)
                    </label>
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        disabled={startingLogin}
                        onClick={() => void handleStartLogin("device")}
                        className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3 py-1.5 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                      >
                        {startingLogin ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <QrCode className="h-3.5 w-3.5" />}
                        {status.authenticated ? "重新扫码 / 添加组织" : "弹窗二维码扫码登录"}
                      </button>
                      {!status.is_remote_client && (
                        <button
                          type="button"
                          disabled={startingLogin}
                          onClick={() => void handleStartLogin("loopback")}
                          className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] px-2.5 py-1.5 text-[11px] font-medium hover:border-[var(--accent)]"
                        >
                          <ExternalLink className="h-3 w-3" /> 本机浏览器授权
                        </button>
                      )}
                    </div>
                  </div>

                  {loginSess && (
                    <div className="flex flex-col items-center gap-2.5 rounded-xl bg-[var(--bg-subtle)] p-4 text-center">
                      {loginSess.state === "STARTING" && (
                        <div className="flex items-center gap-2 text-[var(--ink-muted)]">
                          <Loader2 className="h-4 w-4 animate-spin" /> 正在获取授权二维码...
                        </div>
                      )}
                      {loginSess.qr_svg_data_uri && loginSess.state === "WAITING_SCAN" && (
                        <img
                          src={loginSess.qr_svg_data_uri}
                          alt="钉钉扫码授权二维码"
                          className="h-48 w-48 rounded-lg border border-[var(--border-default)] bg-white p-2"
                        />
                      )}
                      {loginSess.user_code && loginSess.state === "WAITING_SCAN" && (
                        <div className="font-mono text-sm font-bold tracking-wider">授权码：{loginSess.user_code}</div>
                      )}
                      {loginSess.verification_uri && loginSess.state === "WAITING_SCAN" && (
                        <div className="flex flex-wrap items-center justify-center gap-2">
                          <a
                            href={loginSess.verification_uri}
                            target="_blank"
                            rel="noreferrer"
                            className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1 text-[11px] text-[var(--accent)]"
                          >
                            <ExternalLink className="h-3 w-3" /> 打开授权页
                          </a>
                          <button
                            type="button"
                            onClick={() => {
                              void copyToClipboard(loginSess.verification_uri).then((ok) => {
                                if (ok) onToast("info", "已复制授权链接");
                              });
                            }}
                            className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1 text-[11px]"
                          >
                            <Copy className="h-3 w-3" /> 复制链接
                          </button>
                        </div>
                      )}
                      {loginSess.state === "WAITING_SCAN" && (
                        <div className="text-[11px] text-[var(--ink-muted)]">请使用手机钉钉扫码确认，授权成功后自动刷新状态</div>
                      )}
                      {loginSess.state === "AUTHENTICATED" && (
                        <div className="font-semibold text-emerald-600 dark:text-emerald-400">登录成功！</div>
                      )}
                      {loginSess.state === "PAT_PENDING" && (
                        <div className="flex w-full flex-col items-center gap-2.5">
                          <div className="font-semibold text-amber-700 dark:text-amber-300">
                            第 1 步扫码登录已成功，还需确认钉钉只读权限
                          </div>
                          {loginSess.pat_message && (
                            <div className="text-[11px] text-[var(--ink-secondary)]">{loginSess.pat_message}</div>
                          )}
                          {loginSess.pat_qr_svg_data_uri && (
                            <img
                              src={loginSess.pat_qr_svg_data_uri}
                              alt="钉钉权限确认二维码"
                              className="h-52 w-52 rounded-lg border border-[var(--border-default)] bg-white p-2"
                            />
                          )}
                          {loginSess.pat_user_code && (
                            <div className="font-mono text-sm font-bold tracking-wider">
                              授权码：{loginSess.pat_user_code}
                            </div>
                          )}
                          <div className="flex flex-wrap items-center justify-center gap-2">
                            {loginSess.pat_auth_uri && (
                              <>
                                <a
                                  href={loginSess.pat_auth_uri}
                                  target="_blank"
                                  rel="noreferrer"
                                  className="inline-flex items-center gap-1 rounded-lg bg-[var(--accent)] px-3 py-1.5 text-[11px] font-semibold text-white hover:bg-[var(--accent-hover)]"
                                >
                                  <ExternalLink className="h-3 w-3" /> 打开权限确认页
                                </a>
                                <button
                                  type="button"
                                  onClick={() => {
                                    void copyToClipboard(loginSess.pat_auth_uri || "").then((ok) => {
                                      if (ok) onToast("info", "已复制权限确认链接");
                                    });
                                  }}
                                  className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-[11px]"
                                >
                                  <Copy className="h-3 w-3" /> 复制链接
                                </button>
                              </>
                            )}
                            <button
                              type="button"
                              onClick={() => {
                                void loadStatus().then(() => {
                                  setLoginSess(null);
                                  onAuthChanged?.();
                                  onToast("success", "已刷新钉钉连接状态");
                                });
                              }}
                              className="inline-flex items-center gap-1 rounded-lg border border-emerald-500/40 bg-emerald-500/10 px-3 py-1.5 text-[11px] font-semibold text-emerald-700 hover:bg-emerald-500/20 dark:text-emerald-300"
                            >
                              <Check className="h-3 w-3" /> 我已完成权限确认
                            </button>
                          </div>
                        </div>
                      )}
                      {["EXPIRED", "CANCELLED", "FAILED"].includes(loginSess.state) && (
                        <div className="text-rose-600 dark:text-rose-400">{loginSess.error || `状态：${loginSess.state}`}</div>
                      )}
                    </div>
                  )}
                </div>
              </>
            )}
          </div>
        ) : !status?.authenticated || !status.active_profile ? (
          <div className="py-10 text-center text-[var(--ink-muted)]">请先在「账号连接」标签完成扫码登录并选定组织账号。</div>
        ) : tab === "wiki" ? (
          <div className="space-y-3">
            {renderScheduleCard(true)}
            <div className="flex items-center justify-between gap-2">
              <div className="flex gap-1.5">
                {(
                  [
                    { id: "all", label: "全部" },
                    { id: "org", label: "组织知识库" },
                    { id: "my", label: "个人知识库" },
                  ] as const
                ).map((opt) => (
                  <button
                    key={opt.id}
                    type="button"
                    onClick={() => {
                      setWikiScope(opt.id);
                      void loadWikis(opt.id);
                    }}
                    className={`rounded-lg px-2.5 py-1 text-[11px] font-medium ${
                      wikiScope === opt.id
                        ? "bg-[var(--accent-soft)] text-[var(--accent)]"
                        : "bg-[var(--bg-subtle)] text-[var(--ink-secondary)]"
                    }`}
                  >
                    {opt.label}
                  </button>
                ))}
              </div>
              <button
                type="button"
                disabled={loadingWikis}
                onClick={() => void loadWikis(wikiScope)}
                className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] px-2.5 py-1 text-[11px]"
              >
                <RefreshCw className={`h-3 w-3 ${loadingWikis ? "animate-spin" : ""}`} /> 刷新列表
              </button>
            </div>

            {loadingWikis ? (
              <div className="flex items-center justify-center gap-2 py-8 text-[var(--ink-muted)]">
                <Loader2 className="h-4 w-4 animate-spin" /> 正在拉取钉钉知识库空间...
              </div>
            ) : wikis.length === 0 ? (
              <div className="py-8 text-center text-[var(--ink-muted)]">未发现可访问的钉钉知识库。</div>
            ) : (
              <div className="space-y-2">
                {wikis.map((sp) => {
                  const connectedVid = wikiMap[sp.workspace_id];
                  return (
                    <div
                      key={sp.workspace_id}
                      className="flex items-center justify-between gap-3 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] px-3.5 py-2.5"
                    >
                      <div className="min-w-0">
                        <div className="truncate font-semibold">{sp.name}</div>
                        <div className="truncate text-[11px] text-[var(--ink-muted)]">
                          {sp.space_type} · 同步为只读本地知识库
                        </div>
                      </div>
                      {connectedVid ? (
                        <div className="flex shrink-0 items-center gap-1.5">
                          <button
                            type="button"
                            disabled={connectingId === sp.workspace_id || disconnectingId === sp.workspace_id}
                            onClick={() => void handleConnectWiki(sp)}
                            className="inline-flex items-center gap-1 rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-3 py-1.5 text-[11px] font-semibold text-[var(--ink-primary)] hover:border-[var(--accent)] hover:text-[var(--accent)] disabled:opacity-50"
                          >
                            <RefreshCw className={`h-3 w-3 ${connectingId === sp.workspace_id ? "animate-spin" : ""}`} />
                            {connectingId === sp.workspace_id ? "同步中..." : "重新同步"}
                          </button>
                          <button
                            type="button"
                            disabled={disconnectingId === sp.workspace_id || connectingId === sp.workspace_id}
                            onClick={() => void handleDisconnectWiki(sp, connectedVid)}
                            className="inline-flex items-center gap-1 rounded-lg border border-rose-200 bg-rose-50/70 px-2.5 py-1.5 text-[11px] font-medium text-rose-700 hover:bg-rose-100 disabled:opacity-50 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300"
                          >
                            断开
                          </button>
                        </div>
                      ) : (
                        <button
                          type="button"
                          disabled={connectingId === sp.workspace_id}
                          onClick={() => void handleConnectWiki(sp)}
                          className="shrink-0 rounded-lg bg-[var(--accent)] px-3 py-1.5 text-[11px] font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                        >
                          {connectingId === sp.workspace_id ? "接入中..." : "接入并同步"}
                        </button>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        ) : (
          <div className="space-y-3">
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
              <label className="space-y-1">
                <span className="text-[11px] text-[var(--ink-muted)]">听记范围</span>
                <select
                  value={minScope}
                  onChange={(e) => setMinScope(e.target.value as "mine" | "shared" | "all")}
                  className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs"
                >
                  <option value="all">全部可访问</option>
                  <option value="mine">我创建的</option>
                  <option value="shared">共享给我的</option>
                </select>
              </label>
              <label className="space-y-1">
                <span className="text-[11px] text-[var(--ink-muted)]">回溯天数</span>
                <input
                  type="number"
                  min={1}
                  max={365}
                  value={minDays}
                  onChange={(e) => setMinDays(Math.max(1, Number(e.target.value) || 30))}
                  className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs"
                />
              </label>
              <label className="space-y-1">
                <span className="text-[11px] text-[var(--ink-muted)]">标签筛选（可选）</span>
                <select
                  value={minTagId}
                  onChange={(e) => setMinTagId(e.target.value)}
                  className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs"
                >
                  <option value="">不限标签</option>
                  {(minPreview?.tags || []).map((t) => (
                    <option key={t.tag_id} value={t.tag_id}>
                      {t.name}
                    </option>
                  ))}
                </select>
              </label>
            </div>

            <div className="flex items-end gap-2">
              <label className="flex-1 space-y-1">
                <span className="text-[11px] text-[var(--ink-muted)]">本地知识库名称</span>
                <input
                  type="text"
                  value={minName}
                  onChange={(e) => setMinName(e.target.value)}
                  placeholder={`钉钉听记（近${minDays}天）`}
                  className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs"
                />
              </label>
              <button
                type="button"
                disabled={loadingMin}
                onClick={() => void loadMinutesPreview(minScope, minDays, minTagId)}
                className="rounded-lg border border-[var(--border-strong)] px-3 py-1.5 text-[11px] font-medium"
              >
                {loadingMin ? "查询中..." : "预览条数"}
              </button>
              <button
                type="button"
                disabled={connectingMin}
                onClick={() => void handleConnectMinutes()}
                className="rounded-lg bg-[var(--accent)] px-3 py-1.5 text-[11px] font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
              >
                {connectingMin ? "创建中..." : "创建并同步"}
              </button>
            </div>

            <div className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-3 text-[11px] text-[var(--ink-muted)]">
              仅拉取文本产物（基础信息、摘要、关键词、行动项、完整逐字稿），不下载音视频原文件，摘要图片不会离线保存。
            </div>

            {minPreview && (
              <div className="space-y-1.5">
                <div className="font-semibold text-[var(--ink-secondary)]">
                  预览命中 {minPreview.count} 条{minPreview.complete ? "" : "（仅展示首屏样本）"}
                </div>
                {minPreview.sample_items.map((it) => (
                  <div
                    key={it.task_uuid}
                    className="flex items-center justify-between rounded-lg border border-[var(--border-default)] px-3 py-1.5"
                  >
                    <span className="truncate font-medium">{it.title || it.task_uuid}</span>
                    <span className="shrink-0 text-[10px] text-[var(--ink-muted)]">{it.recorded_at || it.status}</span>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>
    </dialog>
  );
};
