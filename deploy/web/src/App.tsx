import React, { Suspense, lazy, useCallback, useEffect, useRef, useState } from "react";
import { api, subscribeLogStream } from "./api/client";
import { AgentConfigModal } from "./components/AgentConfigModal";
import { ChangePasswordModal } from "./components/ChangePasswordModal";
import { DevicePairModal } from "./components/DevicePairModal";
import { ToastHost, type ToastItem } from "./components/ToastHost";
import { UpdateModal } from "./components/UpdateModal";
import { AppShell, type WorkspaceTab } from "./layouts/AppShell";
import {
  checkForAppUpdate,
  getBootstrapConfig,
  type AppUpdateHandle,
  type UpdateProgress,
} from "./platform/adapter";
import { ThemeProvider } from "./theme";
import { resolveBootOrCalibrationTab } from "./utils/assistantPoolRules";
import {
  PAIR_POLL_ACTIVE_MS,
  PAIR_POLL_IDLE_MS,
  pruneDismissedPairIds,
  shouldAutoOpenPairModal,
  syncPairExpiries,
  syncPairSelections,
  validatePairSelection,
  type PairExpiryMap,
  type PairSelection,
  type PairSelectionMap,
} from "./utils/devicePairing";
import {
  UPDATE_CHECK_INITIAL_DELAY_MS,
  UPDATE_CHECK_INTERVAL_MS,
  applySkipVersionAction,
  applySnoozeAction,
  loadUpdatePromptState,
  markCheckedAt,
  saveUpdatePromptState,
  shouldAutoPromptUpdate,
  shouldRunScheduledCheck,
} from "./utils/updatePolicy";
import type {
  AssistantConfigResponse,
  AsyncJobRecord,
  DevicePairRequest,
  DevicePairVaultOption,
  LogInvocation,
  LogStatsResponse,
  OverviewResponse,
  RuntimeMode,
  WorkbenchJumpPayload,
} from "./types";

const AskHomePage = lazy(() =>
  import("./pages/AskHomePage").then((m) => ({ default: m.AskHomePage })),
);
const AccessPage = lazy(() =>
  import("./pages/AccessPage").then((m) => ({ default: m.AccessPage })),
);
const CitationViewerPage = lazy(() =>
  import("./pages/CitationViewerPage").then((m) => ({ default: m.CitationViewerPage })),
);
const MemoryPage = lazy(() =>
  import("./pages/MemoryPage").then((m) => ({ default: m.MemoryPage })),
);
const NetworkPage = lazy(() =>
  import("./pages/NetworkPage").then((m) => ({ default: m.NetworkPage })),
);
const VaultsPage = lazy(() =>
  import("./pages/VaultsPage").then((m) => ({ default: m.VaultsPage })),
);
const WorkbenchPage = lazy(() =>
  import("./pages/WorkbenchPage").then((m) => ({ default: m.WorkbenchPage })),
);

const BOOT_TAB_HINT_KEY = "wctx.boot_tab_hint";

function readBootTabHint(): WorkspaceTab {
  try {
    const saved =
      typeof window !== "undefined" ? window.localStorage.getItem(BOOT_TAB_HINT_KEY) : null;
    if (saved === "ask" || saved === "vaults") return saved;
  } catch {
    // ignore storage access errors
  }
  return "vaults";
}

function writeBootTabHint(tab: WorkspaceTab): void {
  if (tab !== "ask" && tab !== "vaults") return;
  try {
    if (typeof window !== "undefined") {
      window.localStorage.setItem(BOOT_TAB_HINT_KEY, tab);
    }
  } catch {
    // ignore storage access errors
  }
}

const PageSuspenseFallback: React.FC = () => (
  <div className="flex flex-1 items-center justify-center bg-[var(--bg-app)] p-6">
    <div className="h-4 w-32 animate-pulse rounded bg-[var(--bg-muted)]" />
  </div>
);

const AppInner: React.FC = () => {
  const [tab, setTab] = useState<WorkspaceTab>(() => readBootTabHint());
  const [bootResolved, setBootResolved] = useState(false);
  const [mode, setMode] = useState<RuntimeMode>("web");
  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [stats, setStats] = useState<LogStatsResponse | null>(null);
  const [logs, setLogs] = useState<LogInvocation[]>([]);
  const [sseConnected, setSseConnected] = useState(false);
  const [loading, setLoading] = useState(true);
  const [bootError, setBootError] = useState("");
  const [toasts, setToasts] = useState<ToastItem[]>([]);

  // Single source of truth for Assistant config (controlled by AppInner)
  const [assistantConfig, setAssistantConfig] = useState<AssistantConfigResponse | null>(null);
  const [assistantSupported, setAssistantSupported] = useState(true);
  const [assistantForbiddenReason, setAssistantForbiddenReason] = useState("");
  const [configLoading, setConfigLoading] = useState(true);

  // Active Vault, Global Agent Modal & Cross-Pane Deep Links
  const [activeVaultId, setActiveVaultId] = useState("");
  const [agentModalOpen, setAgentModalOpen] = useState(false);
  const [changePwdModalOpen, setChangePwdModalOpen] = useState(false);
  const [remoteAuthMode, setRemoteAuthMode] = useState(false);
  const [authUsername, setAuthUsername] = useState("root");
  const [externalQuery, setExternalQuery] = useState("");
  const [openOnboardSignal, setOpenOnboardSignal] = useState(0);
  const [focusPairSignal, setFocusPairSignal] = useState(0);
  const [assistantRefreshSignal, setAssistantRefreshSignal] = useState(0);
  const [pendingJump, setPendingJump] = useState<WorkbenchJumpPayload | null>(null);
  const bootDecidedRef = useRef(false);
  const userNavigatedRef = useRef(false);
  const tabRef = useRef<WorkspaceTab>(tab);
  tabRef.current = tab;
  const configGenRef = useRef(0);
  const configAbortRef = useRef<AbortController | null>(null);
  const assistantConfigRef = useRef<AssistantConfigResponse | null>(assistantConfig);
  assistantConfigRef.current = assistantConfig;
  const [compileJobs, setCompileJobs] = useState<Record<string, AsyncJobRecord>>({});
  const [syncJobs, setSyncJobs] = useState<Record<string, AsyncJobRecord>>({});
  const [availableUpdate, setAvailableUpdate] = useState<AppUpdateHandle | null>(null);
  const [updateModalOpen, setUpdateModalOpen] = useState(false);
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  const [installingUpdate, setInstallingUpdate] = useState(false);
  const [updateProgress, setUpdateProgress] = useState<UpdateProgress | null>(null);
  const [updateError, setUpdateError] = useState("");
  const [pairRequests, setPairRequests] = useState<DevicePairRequest[]>([]);
  const [pairVaults, setPairVaults] = useState<DevicePairVaultOption[]>([]);
  const [pairExpiries, setPairExpiries] = useState<PairExpiryMap>({});
  const [pairSelections, setPairSelections] = useState<PairSelectionMap>({});
  const [pairModalOpen, setPairModalOpen] = useState(false);
  const [pairFocusRequestId, setPairFocusRequestId] = useState("");
  const [pairBusyAction, setPairBusyAction] = useState<{
    requestId: string;
    action: "approve" | "reject";
  } | null>(null);
  const [pairError, setPairError] = useState("");
  const dismissedPairIdsRef = useRef<Set<string>>(new Set());
  const pairModalOpenRef = useRef(false);
  pairModalOpenRef.current = pairModalOpen;
  const pairPollInFlightRef = useRef(false);
  const pairRequestsRef = useRef<DevicePairRequest[]>([]);
  pairRequestsRef.current = pairRequests;
  const pairSelectionsRef = useRef<PairSelectionMap>({});
  pairSelectionsRef.current = pairSelections;
  const availableUpdateRef = useRef<AppUpdateHandle | null>(null);
  availableUpdateRef.current = availableUpdate;
  const inFlightUpdateCheckRef = useRef<Promise<AppUpdateHandle | null> | null>(null);
  const checkingUpdateRef = useRef(false);
  checkingUpdateRef.current = checkingUpdate;
  const installingUpdateRef = useRef(false);
  installingUpdateRef.current = installingUpdate;
  const updateModalOpenRef = useRef(false);
  updateModalOpenRef.current = updateModalOpen;
  const agentModalOpenRef = useRef(false);
  agentModalOpenRef.current = agentModalOpen;
  const updateErrorRef = useRef("");
  updateErrorRef.current = updateError;
  const overviewVersionRef = useRef<string | undefined>(undefined);
  overviewVersionRef.current = overview?.version;
  const sessionDismissedVersionRef = useRef<string | null>(null);
  const compilePollErrorsRef = useRef<Record<string, number>>({});
  const syncPollErrorsRef = useRef<Record<string, number>>({});
  const vaultsRef = useRef(overview?.vaults || []);
  vaultsRef.current = overview?.vaults || [];

  const handleTrackCompileJob = useCallback((vid: string, job: AsyncJobRecord) => {
    if (!vid || !job?.job_id || job.status !== "running") return;
    compilePollErrorsRef.current[vid] = 0;
    setCompileJobs((prev) => ({ ...prev, [vid]: job }));
  }, []);

  const handleTrackSyncJob = useCallback((vid: string, job: AsyncJobRecord) => {
    if (!vid || !job?.job_id || job.status !== "running") return;
    syncPollErrorsRef.current[vid] = 0;
    setSyncJobs((prev) => ({ ...prev, [vid]: job }));
  }, []);

  const pushToast = useCallback((kind: "success" | "error" | "info", message: string) => {
    const id = `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
    setToasts((prev) => [...prev, { id, kind, message }]);
    setTimeout(() => {
      setToasts((prev) => prev.filter((t) => t.id !== id));
    }, 4500);
  }, []);

  const refreshStats = useCallback(async () => {
    try {
      const st = await api.logsStats(24);
      setStats(st);
    } catch {
      // non-fatal
    }
  }, []);

  const applyAssistantConfigResult = useCallback(
    (res: {
      supported: boolean;
      forbidden?: boolean;
      error?: string;
      config: AssistantConfigResponse | null;
    }) => {
      setAssistantSupported(res.supported);
      if (res.forbidden) {
        setAssistantForbiddenReason(res.error || "内置问答当前不可用");
        setAssistantConfig(null);
      } else {
        setAssistantForbiddenReason("");
        setAssistantConfig(res.config);
      }
      setConfigLoading(false);
    },
    [],
  );

  const applyDirectAssistantConfig = useCallback((cfg: AssistantConfigResponse) => {
    configGenRef.current += 1;
    configAbortRef.current?.abort();
    configAbortRef.current = null;
    setAssistantSupported(true);
    setAssistantForbiddenReason("");
    setAssistantConfig(cfg);
    setConfigLoading(false);
  }, []);

  const refreshAssistantConfig = useCallback(
    async (opts?: {
      skipRemoteProbe?: boolean;
      timeoutMs?: number;
      isBoot?: boolean;
      allowCalibrationTabPromote?: boolean;
    }) => {
      configGenRef.current += 1;
      const myGen = configGenRef.current;
      configAbortRef.current?.abort();
      const ctrl = new AbortController();
      configAbortRef.current = ctrl;
      if (!opts?.isBoot && !assistantConfigRef.current) {
        setConfigLoading(true);
      }
      try {
        const res = await api.getAssistantConfig({
          skipRemoteProbe: opts?.skipRemoteProbe,
          timeoutMs: opts?.timeoutMs,
          signal: ctrl.signal,
        });
        if (myGen !== configGenRef.current) return null;
        applyAssistantConfigResult(res);
        if (opts?.isBoot && !bootDecidedRef.current) {
          bootDecidedRef.current = true;
          const nextTab = resolveBootOrCalibrationTab({
            currentTab: tabRef.current,
            userNavigated: userNavigatedRef.current,
            isInitialBoot: true,
            configRes: res,
          });
          setTab(nextTab);
          writeBootTabHint(nextTab);
          setBootResolved(true);
        } else if (opts?.allowCalibrationTabPromote) {
          const nextTab = resolveBootOrCalibrationTab({
            currentTab: tabRef.current,
            userNavigated: userNavigatedRef.current,
            isInitialBoot: false,
            configRes: res,
          });
          if (nextTab !== tabRef.current) {
            setTab(nextTab);
            writeBootTabHint(nextTab);
          }
        }
        return { res, gen: myGen };
      } catch {
        if (myGen !== configGenRef.current) return null;
        setConfigLoading(false);
        if (opts?.isBoot && !bootDecidedRef.current) {
          bootDecidedRef.current = true;
          const nextTab = resolveBootOrCalibrationTab({
            currentTab: tabRef.current,
            userNavigated: userNavigatedRef.current,
            isInitialBoot: true,
            configRes: null,
          });
          setTab(nextTab);
          setBootResolved(true);
        }
        return { res: null, gen: myGen };
      }
    },
    [applyAssistantConfigResult],
  );

  const applyOverviewSnapshot = useCallback((ov: OverviewResponse) => {
    setOverview(ov);
    if (ov.vaults.length > 0) {
      setActiveVaultId((prev) =>
        prev && ov.vaults.some((v) => v.id === prev) ? prev : ov.vaults[0].id,
      );
    }
    setCompileJobs((prev) => {
      const next = { ...prev };
      let changed = false;
      for (const v of ov.vaults) {
        if (v.compile_job?.status === "running") {
          const cur = next[v.id];
          const incomingDone = v.compile_job.progress?.done ?? 0;
          const curDone = cur?.progress?.done ?? -1;
          if (!cur || cur.job_id !== v.compile_job.job_id || incomingDone >= curDone) {
            next[v.id] = v.compile_job;
            changed = true;
          }
        }
      }
      return changed ? next : prev;
    });
    setSyncJobs((prev) => {
      const next = { ...prev };
      let changed = false;
      for (const v of ov.vaults) {
        if (v.sync_job?.status === "running") {
          const cur = next[v.id];
          if (!cur || cur.job_id !== v.sync_job.job_id) {
            next[v.id] = v.sync_job;
            changed = true;
          } else {
            const incomingDone = v.sync_job.progress?.done ?? 0;
            const curDone = cur.progress?.done ?? -1;
            const incomingPhase = v.sync_job.progress?.phase ?? "";
            const curPhase = cur.progress?.phase ?? "";
            if (incomingPhase !== curPhase || incomingDone >= curDone) {
              next[v.id] = v.sync_job;
              changed = true;
            }
          }
        }
      }
      return changed ? next : prev;
    });
    setBootError("");
  }, []);

  const refresh = useCallback(async () => {
    setLoading(true);
    try {
      const [ov, st] = await Promise.all([
        api.overview(),
        api.logsStats(24).catch(() => null),
        refreshAssistantConfig(),
      ]);
      applyOverviewSnapshot(ov);
      if (st) setStats(st);
      setAssistantRefreshSignal((n) => n + 1);
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      setBootError(msg);
      pushToast("error", msg);
    } finally {
      setLoading(false);
      setBootResolved(true);
    }
  }, [applyOverviewSnapshot, pushToast, refreshAssistantConfig]);

  useEffect(() => {
    let disposed = false;
    void (async () => {
      try {
        const boot = await getBootstrapConfig();
        if (disposed) return;
        setMode(boot.mode);
        setRemoteAuthMode(Boolean(boot.remoteAuthMode));
        if (boot.authUsername) setAuthUsername(boot.authUsername);

        const fastConfigPromise = refreshAssistantConfig({
          skipRemoteProbe: true,
          timeoutMs: 900,
          isBoot: true,
        }).then((outcome) => {
          if (disposed || !outcome) return;
          const { res, gen } = outcome;
          const needsCalibration =
            !res ||
            Boolean(res.config?.remote_probe_skipped) ||
            Object.values(res.config?.vaults || {}).some((v) => v.probe_pending);
          if (needsCalibration && gen === configGenRef.current) {
            void refreshAssistantConfig({ allowCalibrationTabPromote: true });
          }
        });

        const fastOverviewPromise = api
          .overview({ skipRemoteProbe: true })
          .then((ov) => {
            if (disposed) return;
            applyOverviewSnapshot(ov);
            setLoading(false);
            const hasRemoteOrPending = ov.vaults.some(
              (v) => v.probe_pending || (v.kind === "remote" && !v.disconnected),
            );
            if (hasRemoteOrPending) {
              void api
                .overview()
                .then((fullOv) => {
                  if (!disposed) applyOverviewSnapshot(fullOv);
                })
                .catch(() => {});
            }
          })
          .catch((e) => {
            if (disposed) return;
            const msg = e instanceof Error ? e.message : String(e);
            setBootError(msg);
            pushToast("error", msg);
            setLoading(false);
            setBootResolved(true);
          });

        const fastStatsPromise = api
          .logsStats(24)
          .then((st) => {
            if (!disposed) setStats(st);
          })
          .catch(() => {});

        await Promise.all([fastConfigPromise, fastOverviewPromise, fastStatsPromise]);
      } catch (e) {
        if (disposed) return;
        setBootError(e instanceof Error ? e.message : String(e));
        setLoading(false);
        setConfigLoading(false);
        setBootResolved(true);
      }
    })();
    return () => {
      disposed = true;
      configGenRef.current += 1;
      configAbortRef.current?.abort();
      configAbortRef.current = null;
    };
  }, [applyOverviewSnapshot, pushToast, refreshAssistantConfig]);

  // Subscribe to real-time SSE telemetry stream once at root
  useEffect(() => {
    if (!overview) return;
    const stop = subscribeLogStream({
      onInit: (items) => {
        setLogs(items);
      },
      onLog: (item) => {
        setLogs((prev) => {
          if (prev.some((x) => x.id === item.id)) return prev;
          return [item, ...prev].slice(0, 250);
        });
        void refreshStats();
      },
      onStatus: (ok) => setSseConnected(ok),
    });
    return () => stop();
  }, [Boolean(overview), refreshStats]);

  // Poll hydrating vaults reliably via interval until all vaults finish hydrating
  const hasHydratingVault = Boolean(overview?.vaults?.some((v) => v.hydrating));
  useEffect(() => {
    if (!hasHydratingVault) return;
    const iv = setInterval(() => {
      void api
        .overview({ skipRemoteProbe: true })
        .then((ov) => setOverview(ov))
        .catch(() => {});
    }, 1500);
    return () => clearInterval(iv);
  }, [hasHydratingVault]);

  // Low-frequency 30s silent heartbeat when remote vaults exist so gateway disconnects surface automatically
  const hasRemoteVault = Boolean(overview?.vaults?.some((v) => v.kind === "remote" && !v.disconnected));
  useEffect(() => {
    if (!hasRemoteVault) return;
    const silentProbe = () => {
      if (typeof document !== "undefined" && document.visibilityState !== "visible") return;
      void api
        .overview()
        .then((ov) => setOverview(ov))
        .catch(() => {});
    };
    const iv = setInterval(silentProbe, 30000);
    document.addEventListener("visibilitychange", silentProbe);
    return () => {
      clearInterval(iv);
      document.removeEventListener("visibilitychange", silentProbe);
    };
  }, [hasRemoteVault]);

  // Root-level compile job polling so progress persists across tab switches & transient failures
  const runningCompileKey = Object.entries(compileJobs)
    .filter(([, job]) => job?.status === "running" && job.job_id)
    .map(([vid, job]) => `${vid}:${job.job_id}`)
    .sort()
    .join(",");

  useEffect(() => {
    if (!runningCompileKey) return;
    let cancelled = false;
    const entries = runningCompileKey.split(",").map((pair) => {
      const idx = pair.indexOf(":");
      return [pair.slice(0, idx), pair.slice(idx + 1)] as const;
    });

    const pollOnce = async () => {
      for (const [vid, jobId] of entries) {
        if (cancelled) return;
        try {
          const st = await api.getJob(jobId);
          if (cancelled) return;
          compilePollErrorsRef.current[vid] = 0;

          if (st.status === "running") {
            setCompileJobs((prev) => {
              const cur = prev[vid];
              if (cur && cur.job_id !== st.job_id) return prev;
              return { ...prev, [vid]: st };
            });
            continue;
          }

          setCompileJobs((prev) => {
            if (!prev[vid] || prev[vid].job_id !== jobId) return prev;
            const nxt = { ...prev };
            delete nxt[vid];
            return nxt;
          });

          const vaultName = vaultsRef.current.find((v) => v.id === vid)?.name || vid;
          if (st.status === "done" || st.status === "cancelled") {
            const resObj = (st.result || {}) as {
              compiled_pages?: string[];
              refreshed_pages?: string[];
              skipped_reviewed_pages?: string[];
              skipped_missing_pages?: string[];
              failed_units?: { title?: string; error?: string }[];
              remaining_uncompiled?: number;
              remaining_stale?: number;
              batch_limit?: number;
              cancelled?: boolean;
              noop?: boolean;
            };
            const cCnt = (resObj.compiled_pages || []).length;
            const rCnt = (resObj.refreshed_pages || []).length;
            const skippedRevCnt = (resObj.skipped_reviewed_pages || []).length;
            const skippedMissCnt = (resObj.skipped_missing_pages || []).length;
            const fUnits = resObj.failed_units || [];
            const rem = (resObj.remaining_uncompiled || 0) + (resObj.remaining_stale || 0);
            const batchLimit = resObj.batch_limit ?? 0;
            if (st.status === "cancelled" || resObj.cancelled) {
              pushToast(
                "info",
                cCnt + rCnt > 0
                  ? `「${vaultName}」已停止整理：已保存 ${cCnt + rCnt} 篇并更新索引${rem > 0 ? `，剩余 ${rem} 篇下次可继续` : ""}`
                  : `「${vaultName}」已停止整理`,
              );
            } else if (resObj.noop || (cCnt === 0 && rCnt === 0 && fUnits.length === 0)) {
              if (skippedMissCnt > 0 && skippedRevCnt > 0) {
                pushToast(
                  "info",
                  `「${vaultName}」有 ${skippedMissCnt} 篇摘要的原始文档已删除无法自动更新，另有 ${skippedRevCnt} 篇人工审阅页面受保护已跳过`,
                );
              } else if (skippedMissCnt > 0) {
                pushToast(
                  "info",
                  `「${vaultName}」有 ${skippedMissCnt} 篇摘要引用的原始文档已被删除，无法自动更新（可在知识库目录中检查或清理）`,
                );
              } else if (skippedRevCnt > 0) {
                pushToast(
                  "info",
                  `「${vaultName}」有 ${skippedRevCnt} 篇已人工审阅 (status: reviewed) 页面受保护已跳过，其余文档均已整理完成`,
                );
              } else if (rem > 0) {
                pushToast(
                  "info",
                  `「${vaultName}」本次未生成新摘要，仍有 ${rem} 篇待整理，请刷新后重试`,
                );
              } else {
                pushToast(
                  "info",
                  `「${vaultName}」所有文档都已整理完成，无需重复处理`,
                );
              }
            } else if (rem > 0 && batchLimit > 0) {
              pushToast(
                "success",
                `「${vaultName}」本批已整理 ${cCnt + rCnt} 篇（单次上限 ${batchLimit} 篇），还剩 ${rem} 篇待整理，可在顶部模型设置切换为「全部跑完」`,
              );
            } else if (fUnits.length > 0) {
              const firstErr = fUnits[0]?.error ? `（首个错误：${fUnits[0].error.slice(0, 80)}）` : "";
              pushToast(
                "info",
                `「${vaultName}」整理完成：新增 ${cCnt} 篇、更新 ${rCnt} 篇，另有 ${fUnits.length} 篇失败${firstErr}`,
              );
            } else {
              pushToast(
                "success",
                `「${vaultName}」已全部整理完成：新增 ${cCnt} 篇、更新 ${rCnt} 篇，搜索索引已更新`,
              );
            }
            void refresh();
          } else if (st.status === "failed") {
            pushToast("error", `「${vaultName}」文档整理失败：${st.error || "未知错误"}`);
            void refresh();
          }
        } catch {
          if (cancelled) return;
          const cnt = (compilePollErrorsRef.current[vid] || 0) + 1;
          compilePollErrorsRef.current[vid] = cnt;
          if (cnt >= 8) {
            setCompileJobs((prev) => {
              const nxt = { ...prev };
              delete nxt[vid];
              return nxt;
            });
            const vaultName = vaultsRef.current.find((v) => v.id === vid)?.name || vid;
            pushToast("error", `获取「${vaultName}」整理进度失败，请点击右上角刷新查看最新状态`);
          }
        }
      }
    };

    const iv = setInterval(() => {
      void pollOnce();
    }, 1000);
    return () => {
      cancelled = true;
      clearInterval(iv);
    };
  }, [runningCompileKey, pushToast, refresh]);

  // Root-level sync job polling so syncing state & progress persist across modals/tabs/refresh
  const runningSyncKey = Object.entries(syncJobs)
    .filter(([, job]) => job?.status === "running" && job.job_id)
    .map(([vid, job]) => `${vid}:${job.job_id}`)
    .sort()
    .join(",");

  useEffect(() => {
    if (!runningSyncKey) return;
    let cancelled = false;
    const entries = runningSyncKey.split(",").map((pair) => {
      const idx = pair.indexOf(":");
      return [pair.slice(0, idx), pair.slice(idx + 1)] as const;
    });

    const pollOnce = async () => {
      for (const [vid, jobId] of entries) {
        if (cancelled) return;
        try {
          const st = await api.getJob(jobId);
          if (cancelled) return;
          syncPollErrorsRef.current[vid] = 0;

          if (st.status === "running") {
            setSyncJobs((prev) => {
              const cur = prev[vid];
              if (cur && cur.job_id !== st.job_id) return prev;
              return { ...prev, [vid]: st };
            });
            continue;
          }

          setSyncJobs((prev) => {
            if (!prev[vid] || prev[vid].job_id !== jobId) return prev;
            const nxt = { ...prev };
            delete nxt[vid];
            return nxt;
          });

          const vaultName = vaultsRef.current.find((v) => v.id === vid)?.name || vid;
          if (st.status === "done") {
            const resObj = (st.result || {}) as {
              compile_job?: AsyncJobRecord;
              ima_sync?: { stub_count?: number };
              dingtalk_sync?: { synced_count?: number; skipped_count?: number; stub_count?: number; pending_count?: number };
            };
            const cjob = resObj.compile_job;
            const imaSync = resObj.ima_sync;
            const dtSync = resObj.dingtalk_sync;
            if (cjob?.job_id && cjob.status === "running") {
              handleTrackCompileJob(vid, cjob);
              pushToast("info", `「${vaultName}」同步完成，正在后台整理并刷新索引`);
            } else if (dtSync) {
              const syncedCnt = dtSync.synced_count ?? 0;
              const stubCnt = dtSync.stub_count ?? 0;
              const pendingCnt = dtSync.pending_count ?? 0;
              const extras: string[] = [];
              if (stubCnt > 0) extras.push(`占位 ${stubCnt} 篇`);
              if (pendingCnt > 0) extras.push(`待转写 ${pendingCnt} 条`);
              pushToast(
                extras.length > 0 ? "info" : "success",
                `「${vaultName}」同步完成（更新 ${syncedCnt} 篇${extras.length > 0 ? `，${extras.join("、")}` : ""}）`,
              );
            } else if ((imaSync?.stub_count || 0) > 0) {
              pushToast(
                "info",
                `「${vaultName}」同步完成（其中 ${imaSync?.stub_count} 篇条目在 ima 仅开放摘要，已存为元数据存根）`,
              );
            } else {
              pushToast("success", `「${vaultName}」文档与搜索索引同步完成`);
            }
            void refresh();
          } else if (st.status === "failed") {
            pushToast("error", `「${vaultName}」同步失败：${st.error || "未知错误"}`);
            void refresh();
          } else if (st.status === "cancelled" || st.status === "skipped") {
            void refresh();
          }
        } catch (err) {
          if (cancelled) return;
          const msg = err instanceof Error ? err.message : String(err);
          const cnt = (syncPollErrorsRef.current[vid] || 0) + 1;
          syncPollErrorsRef.current[vid] = cnt;
          if (cnt >= 4 || msg.includes("Unknown job_id")) {
            setSyncJobs((prev) => {
              if (!prev[vid] || prev[vid].job_id !== jobId) return prev;
              const nxt = { ...prev };
              delete nxt[vid];
              return nxt;
            });
            void refresh();
          }
        }
      }
    };

    const firstTimer = setTimeout(() => {
      void pollOnce();
    }, 400);
    const iv = setInterval(() => {
      void pollOnce();
    }, 1000);
    return () => {
      cancelled = true;
      clearTimeout(firstTimer);
      clearInterval(iv);
    };
  }, [runningSyncKey, handleTrackCompileJob, pushToast, refresh]);

  const handleTabChange = useCallback((next: WorkspaceTab) => {
    userNavigatedRef.current = true;
    setTab(next);
    writeBootTabHint(next);
  }, []);

  const handleSelectVault = (vid: string) => {
    setActiveVaultId(vid);
  };

  const handleJumpWorkbench = (vid: string, query = "") => {
    userNavigatedRef.current = true;
    if (vid) setActiveVaultId(vid);
    if (query) setExternalQuery(query);
    setTab("workbench");
  };

  const handleJumpWorkbenchCitation = useCallback((payload: WorkbenchJumpPayload) => {
    userNavigatedRef.current = true;
    if (payload.vaultId) setActiveVaultId(payload.vaultId);
    setPendingJump(payload);
    setTab("workbench");
  }, []);

  const handleConsumeJumpPayload = useCallback(() => {
    setPendingJump(null);
  }, []);

  const handleClearLogs = async () => {
    try {
      await api.logsClear();
      setLogs([]);
      await refreshStats();
      pushToast("info", "已清空查询记录");
    } catch (e) {
      pushToast("error", e instanceof Error ? e.message : String(e));
    }
  };

  useEffect(() => {
    return () => {
      void availableUpdateRef.current?.close();
    };
  }, []);

  const runUpdateCheck = useCallback(
    async (trigger: "startup" | "interval" | "visibility" | "manual") => {
      if (installingUpdateRef.current) return;
      if (trigger === "manual" && checkingUpdateRef.current) return;
      if (trigger === "visibility") {
        const st = loadUpdatePromptState(overviewVersionRef.current);
        if (!shouldRunScheduledCheck(Date.now(), st.lastCheckedAt)) return;
      }

      let checkPromise = inFlightUpdateCheckRef.current;
      if (!checkPromise) {
        checkPromise = checkForAppUpdate({ force: trigger === "manual" }).finally(() => {
          if (inFlightUpdateCheckRef.current === checkPromise) {
            inFlightUpdateCheckRef.current = null;
          }
        });
        inFlightUpdateCheckRef.current = checkPromise;
      } else if (trigger !== "manual") {
        return;
      }

      if (trigger === "manual") {
        setCheckingUpdate(true);
        setUpdateError("");
      }

      try {
        const upd = await checkPromise;
        const nowMs = Date.now();
        saveUpdatePromptState(
          markCheckedAt(loadUpdatePromptState(overviewVersionRef.current, nowMs), nowMs),
        );

        if (!upd) {
          if (trigger === "manual") {
            pushToast(
              "info",
              `当前已是最新版本${overviewVersionRef.current ? ` (v${overviewVersionRef.current})` : ""}`,
            );
          }
          return;
        }

        if (installingUpdateRef.current) {
          void upd.close();
          return;
        }

        const existing = availableUpdateRef.current;
        if (existing && existing.version === upd.version) {
          void upd.close();
        } else {
          if (existing) void existing.close();
          setAvailableUpdate(upd);
        }

        if (trigger === "manual") {
          setUpdateError("");
          setUpdateModalOpen(true);
          return;
        }

        const promptState = loadUpdatePromptState(
          overviewVersionRef.current || upd.currentVersion,
          nowMs,
        );
        const hasActiveOverlay =
          agentModalOpenRef.current ||
          updateModalOpenRef.current ||
          pairModalOpenRef.current ||
          (typeof document !== "undefined" && Boolean(document.querySelector("dialog[open]")));
        const decision = shouldAutoPromptUpdate({
          version: upd.version,
          currentVersion: overviewVersionRef.current || upd.currentVersion,
          nowMs,
          state: promptState,
          sessionDismissedVersion: sessionDismissedVersionRef.current,
          hasActiveOverlay,
        });
        if (decision.prompt) {
          setUpdateError("");
          setUpdateModalOpen(true);
        }
      } catch {
        if (trigger === "manual") {
          pushToast("info", "检查更新失败，请确认服务器可访问 GitHub Releases");
        }
      } finally {
        if (trigger === "manual") {
          setCheckingUpdate(false);
        }
      }
    },
    [pushToast],
  );

  // Scheduled background update checks (startup + 4h interval + wake catch-up)
  useEffect(() => {
    if (!bootResolved) return;
    const startupTimer = setTimeout(() => {
      void runUpdateCheck("startup");
    }, UPDATE_CHECK_INITIAL_DELAY_MS);
    const intervalTimer = setInterval(() => {
      void runUpdateCheck("interval");
    }, UPDATE_CHECK_INTERVAL_MS);
    const onVisibilityChange = () => {
      if (document.visibilityState === "visible") {
        void runUpdateCheck("visibility");
      }
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      clearTimeout(startupTimer);
      clearInterval(intervalTimer);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [bootResolved, runUpdateCheck]);

  const handleManualCheckUpdate = () => {
    void runUpdateCheck("manual");
  };

  const handleSnoozeUpdate = useCallback(() => {
    if (installingUpdateRef.current) return;
    const ver = availableUpdateRef.current?.version;
    if (ver && !updateErrorRef.current) {
      const nowMs = Date.now();
      sessionDismissedVersionRef.current = ver;
      const next = applySnoozeAction(
        loadUpdatePromptState(overviewVersionRef.current, nowMs),
        ver,
        nowMs,
      );
      saveUpdatePromptState(next);
    }
    setUpdateModalOpen(false);
  }, []);

  const handleSkipUpdateVersion = useCallback(() => {
    if (installingUpdateRef.current) return;
    const ver = availableUpdateRef.current?.version;
    if (ver) {
      const nowMs = Date.now();
      sessionDismissedVersionRef.current = ver;
      const next = applySkipVersionAction(
        loadUpdatePromptState(overviewVersionRef.current, nowMs),
        ver,
      );
      saveUpdatePromptState(next);
      pushToast("info", `已跳过 v${ver} 自动弹窗，如需升级可点击顶栏徽标`);
    }
    setUpdateModalOpen(false);
  }, [pushToast]);

  const pollDevicePairRequests = useCallback(async () => {
    if (pairPollInFlightRef.current) return;
    pairPollInFlightRef.current = true;
    try {
      const res = await api.listDevicePairRequests();
      const reqs = Array.isArray(res.requests) ? res.requests : [];
      const vaults = Array.isArray(res.vaults) ? res.vaults : [];
      setPairRequests(reqs);
      setPairVaults(vaults);
      setPairExpiries(syncPairExpiries(reqs, Date.now()));
      setPairSelections((prev) => syncPairSelections(prev, reqs, vaults));
      dismissedPairIdsRef.current = pruneDismissedPairIds(
        dismissedPairIdsRef.current,
        reqs,
      );

      if (reqs.length === 0) {
        setPairModalOpen(false);
        setPairError("");
      } else {
        const hasOtherOpenModal =
          agentModalOpenRef.current ||
          updateModalOpenRef.current ||
          (!pairModalOpenRef.current &&
            typeof document !== "undefined" &&
            Boolean(document.querySelector("dialog[open]")));
        if (
          shouldAutoOpenPairModal({
            requests: reqs,
            dismissedIds: dismissedPairIdsRef.current,
            modalOpen: pairModalOpenRef.current,
            hasOtherOpenModal,
          })
        ) {
          setPairError("");
          const nextUnseen = reqs.find(
            (r) => !dismissedPairIdsRef.current.has(r.request_id),
          );
          if (nextUnseen) setPairFocusRequestId(nextUnseen.request_id);
          setPairModalOpen(true);
        }
      }
    } catch {
      // Transient polling errors should not spam toasts.
    } finally {
      pairPollInFlightRef.current = false;
    }
  }, []);

  const hasOverview = overview !== null;
  const lanGatewayRunning = Boolean(overview?.lan_gateway?.running);
  useEffect(() => {
    if (!hasOverview) return;
    const intervalMs = lanGatewayRunning ? PAIR_POLL_ACTIVE_MS : PAIR_POLL_IDLE_MS;
    void pollDevicePairRequests();
    const iv = window.setInterval(() => {
      if (document.visibilityState === "visible") {
        void pollDevicePairRequests();
      }
    }, intervalMs);
    const onWake = () => {
      if (document.visibilityState === "visible") {
        void pollDevicePairRequests();
      }
    };
    document.addEventListener("visibilitychange", onWake);
    window.addEventListener("focus", onWake);
    return () => {
      window.clearInterval(iv);
      document.removeEventListener("visibilitychange", onWake);
      window.removeEventListener("focus", onWake);
    };
  }, [hasOverview, lanGatewayRunning, pollDevicePairRequests]);

  const handleOpenPairModal = useCallback((requestId?: string) => {
    setPairFocusRequestId(requestId || "");
    setPairError("");
    setPairModalOpen(true);
  }, []);

  const handleDismissPairModal = useCallback(() => {
    const next = new Set(dismissedPairIdsRef.current);
    for (const r of pairRequestsRef.current) {
      next.add(r.request_id);
    }
    dismissedPairIdsRef.current = next;
    setPairModalOpen(false);
    setPairError("");
  }, []);

  const handleChangePairSelection = useCallback(
    (requestId: string, nextSel: PairSelection) => {
      setPairError("");
      setPairSelections((prev) => ({ ...prev, [requestId]: nextSel }));
    },
    [],
  );

  const handleApprovePairRequest = useCallback(
    async (requestId: string) => {
      const sel = pairSelectionsRef.current[requestId] || { vaults: [], scopes: [] };
      const check = validatePairSelection(sel);
      if (!check.valid) {
        setPairError(check.error);
        return;
      }
      setPairBusyAction({ requestId, action: "approve" });
      setPairError("");
      try {
        const res = await api.approveDevicePairRequest(requestId, {
          allowed_vaults: sel.vaults,
          scopes: sel.scopes,
        });
        dismissedPairIdsRef.current.delete(requestId);
        setPairRequests((prev) => {
          const remaining = prev.filter((r) => r.request_id !== requestId);
          if (remaining.length === 0) setPairModalOpen(false);
          return remaining;
        });
        pushToast(
          "success",
          `已允许「${res.device_name || res.device_id}」连接，授权 ${res.allowed_vaults.length} 个知识库`,
        );
        void refresh();
        void pollDevicePairRequests();
      } catch (e) {
        setPairError(e instanceof Error ? e.message : String(e));
        void pollDevicePairRequests();
      } finally {
        setPairBusyAction(null);
      }
    },
    [pollDevicePairRequests, pushToast, refresh],
  );

  const handleRejectPairRequest = useCallback(
    async (requestId: string) => {
      setPairBusyAction({ requestId, action: "reject" });
      setPairError("");
      try {
        await api.rejectDevicePairRequest(requestId);
        dismissedPairIdsRef.current.delete(requestId);
        setPairRequests((prev) => {
          const remaining = prev.filter((r) => r.request_id !== requestId);
          if (remaining.length === 0) setPairModalOpen(false);
          return remaining;
        });
        pushToast("info", "已拒绝设备配对请求");
        void pollDevicePairRequests();
      } catch (e) {
        setPairError(e instanceof Error ? e.message : String(e));
        void pollDevicePairRequests();
      } finally {
        setPairBusyAction(null);
      }
    },
    [pollDevicePairRequests, pushToast],
  );

  const handleInstallUpdate = async () => {
    if (!availableUpdate || installingUpdate) return;
    setInstallingUpdate(true);
    setUpdateError("");
    setUpdateProgress({ phase: "downloading", downloaded: 0, percent: 0 });
    let restartRequired = false;
    try {
      await availableUpdate.install((p) => {
        if (p.phase === "restart_required") restartRequired = true;
        setUpdateProgress(p);
      });
      if (restartRequired) {
        setInstallingUpdate(false);
      }
    } catch (e) {
      setUpdateError(e instanceof Error ? e.message : String(e));
      setInstallingUpdate(false);
    }
  };

  if (!bootResolved && !bootError) {
    return (
      <div className="flex h-screen w-screen flex-col overflow-hidden bg-[var(--bg-app)] text-[var(--ink-primary)]">
        <header className="flex h-12 shrink-0 items-center justify-between border-b border-[var(--border-default)] bg-[var(--bg-toolbar)] px-4">
          <div className="h-5 w-28 animate-pulse rounded bg-[var(--bg-muted)]" />
          <div className="h-7 w-72 animate-pulse rounded-lg bg-[var(--bg-muted)]" />
          <div className="h-7 w-24 animate-pulse rounded-lg bg-[var(--bg-muted)]" />
        </header>
        <div className="flex flex-1 items-center justify-center p-6">
          <div className="h-4 w-40 animate-pulse rounded bg-[var(--bg-muted)]" />
        </div>
      </div>
    );
  }

  if (bootError && !overview) {
    return (
      <div className="flex h-screen w-screen flex-col items-center justify-center bg-[var(--bg-app)] p-6 text-center text-[var(--ink-primary)]">
        <div className="max-w-md rounded-2xl border border-rose-300 bg-[var(--bg-surface)] p-6 shadow-xl dark:border-rose-700">
          <h1 className="text-[15px] font-bold text-rose-700 dark:text-rose-300">
            无法连接本地 wiki-context 服务
          </h1>
          <p className="mt-2 font-mono text-xs text-[var(--ink-secondary)]">{bootError}</p>
          <button
            type="button"
            onClick={() => void refresh()}
            className="mt-4 rounded-lg bg-[var(--accent)] px-4 py-2 text-xs font-semibold text-white hover:bg-[var(--accent-hover)]"
          >
            重试连接
          </button>
        </div>
      </div>
    );
  }

  return (
    <>
      <AppShell
        activeTab={tab}
        onTabChange={handleTabChange}
        overview={overview}
        stats={stats}
        mode={mode}
        loading={loading}
        activeVaultId={activeVaultId}
        onSelectVault={handleSelectVault}
        onQuickGapQuery={(vid, term) => handleJumpWorkbench(vid, term)}
        onQuickOnboard={() => {
          handleTabChange("vaults");
          setOpenOnboardSignal((n) => n + 1);
        }}
        onOpenAgentConfig={() => setAgentModalOpen(true)}
        onQuickPair={() => {
          handleTabChange("network");
          setFocusPairSignal((n) => n + 1);
        }}
        pendingPairCount={pairRequests.length}
        onOpenPairModal={() => handleOpenPairModal()}
        compileJobs={compileJobs}
        syncJobs={syncJobs}
        onRefresh={() => void refresh()}
        availableUpdateVersion={availableUpdate?.version}
        checkingUpdate={checkingUpdate}
        onCheckUpdate={() => void handleManualCheckUpdate()}
        onOpenUpdateModal={() => {
          setUpdateError("");
          setUpdateModalOpen(true);
        }}
        hideSourceRail={tab === "ask"}
        remoteAuthMode={remoteAuthMode}
        authUsername={authUsername}
        onOpenChangePassword={() => setChangePwdModalOpen(true)}
        onLogout={() => void api.logoutAdmin()}
      >
        <Suspense fallback={<PageSuspenseFallback />}>
          <div className={tab === "ask" ? "flex min-h-0 flex-1 overflow-hidden" : "hidden"}>
            <AskHomePage
              visible={tab === "ask"}
              refreshSignal={assistantRefreshSignal}
              assistantConfig={assistantConfig}
              assistantSupported={assistantSupported}
              assistantForbiddenReason={assistantForbiddenReason}
              configLoading={configLoading}
              onRefreshConfig={async () => {
                await refreshAssistantConfig();
              }}
              onApplyAssistantConfig={applyDirectAssistantConfig}
              onOpenAgentConfig={() => setAgentModalOpen(true)}
              onOpenVaultsPage={() => handleTabChange("vaults")}
              onJumpWorkbenchCitation={handleJumpWorkbenchCitation}
              onToast={pushToast}
            />
          </div>

          {tab === "workbench" && (
            <WorkbenchPage
              vaults={overview?.vaults || []}
              activeVaultId={activeVaultId}
              onSelectVault={handleSelectVault}
              tokens={overview?.tokens || []}
              acl={overview?.acl || {}}
              stats={stats}
              logs={logs}
              sseConnected={sseConnected}
              onRefreshStats={() => void refreshStats()}
              onClearLogs={handleClearLogs}
              externalQuery={externalQuery}
              onConsumeExternalQuery={() => setExternalQuery("")}
              jumpPayload={pendingJump}
              onConsumeJumpPayload={handleConsumeJumpPayload}
              onToast={pushToast}
            />
          )}

          {tab === "vaults" && (
            <VaultsPage
              vaults={overview?.vaults || []}
              vaultsDir={overview?.vaults_dir}
              activeVaultId={activeVaultId}
              onSelectVault={handleSelectVault}
              llmCompiler={overview?.llm_compiler || null}
              stats={stats}
              compileJobs={compileJobs}
              onTrackCompileJob={handleTrackCompileJob}
              syncJobs={syncJobs}
              onTrackSyncJob={handleTrackSyncJob}
              openOnboardSignal={openOnboardSignal}
              onOpenAgentConfig={() => setAgentModalOpen(true)}
              onRefresh={() => refresh()}
              onToast={pushToast}
              onOpenPlayground={(vid, q) => handleJumpWorkbench(vid, q || "")}
              onOpenMemoryPage={() => handleTabChange("memory")}
            />
          )}

          {tab === "memory" && (
            <MemoryPage
              vaults={overview?.vaults || []}
              clients={overview?.clients || []}
              llmCompiler={overview?.llm_compiler || null}
              memoryMcpEnabled={Boolean(overview?.memory_mcp_enabled)}
              onOpenAgentConfig={() => setAgentModalOpen(true)}
              onRefresh={() => void refresh()}
              onToast={pushToast}
            />
          )}

          {tab === "access" && (
            <AccessPage
              vaults={overview?.vaults || []}
              tokens={overview?.tokens || []}
              acl={overview?.acl || {}}
              groupVaults={overview?.group_vaults || {}}
              lan={overview?.lan_gateway || null}
              gatewayBaseUrl={overview?.gateway_base_url || ""}
              onRefresh={() => void refresh()}
              onToast={pushToast}
            />
          )}

          {tab === "network" && (
            <NetworkPage
              lan={overview?.lan_gateway || null}
              vaults={overview?.vaults || []}
              clients={overview?.clients || []}
              tokens={overview?.tokens || []}
              groupVaults={overview?.group_vaults || {}}
              gatewayBaseUrl={overview?.gateway_base_url || ""}
              stats={stats}
              memoryMcpEnabled={Boolean(overview?.memory_mcp_enabled)}
              clientMcpTopology={overview?.client_mcp_topology || "legacy"}
              mcpEngineStatus={overview?.mcp_engine_status || null}
              focusPairSignal={focusPairSignal}
              pairRequests={pairRequests}
              onOpenPairModal={handleOpenPairModal}
              onRefresh={() => void refresh()}
              onToast={pushToast}
            />
          )}
        </Suspense>
      </AppShell>

      <AgentConfigModal
        open={agentModalOpen}
        llmCompiler={overview?.llm_compiler || null}
        onClose={() => setAgentModalOpen(false)}
        onSaved={() => void refresh()}
        onToast={pushToast}
      />

      <ChangePasswordModal
        open={changePwdModalOpen}
        username={authUsername}
        onClose={() => setChangePwdModalOpen(false)}
        onToast={pushToast}
      />

      <DevicePairModal
        open={pairModalOpen}
        requests={pairRequests}
        vaults={pairVaults}
        expiries={pairExpiries}
        selections={pairSelections}
        initialRequestId={pairFocusRequestId}
        busyAction={pairBusyAction}
        error={pairError}
        onChangeSelection={handleChangePairSelection}
        onApprove={(rid) => void handleApprovePairRequest(rid)}
        onReject={(rid) => void handleRejectPairRequest(rid)}
        onDismiss={handleDismissPairModal}
      />

      <UpdateModal
        open={updateModalOpen}
        updateInfo={availableUpdate}
        installing={installingUpdate}
        progress={updateProgress}
        error={updateError}
        onInstall={() => void handleInstallUpdate()}
        onSnooze={handleSnoozeUpdate}
        onSkipVersion={handleSkipUpdateVersion}
      />

      <ToastHost
        toasts={toasts}
        onDismiss={(id) => setToasts((prev) => prev.filter((t) => t.id !== id))}
      />
    </>
  );
};

export const App: React.FC = () => {
  const isCitationView =
    typeof window !== "undefined" &&
    new URLSearchParams(window.location.search).get("view") === "citation";

  return (
    <ThemeProvider>
      <Suspense fallback={<PageSuspenseFallback />}>
        {isCitationView ? <CitationViewerPage /> : <AppInner />}
      </Suspense>
    </ThemeProvider>
  );
};

export default App;
