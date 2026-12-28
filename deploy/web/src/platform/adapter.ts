import type { BootstrapConfig, WebUpdateCheckResponse, WebUpdateStatus } from "../types";
import { isStaleCsrfError } from "../utils/csrf.ts";
import { isServerRestarted } from "../utils/updatePolicy.ts";

declare global {
  interface Window {
    __WCTX_BOOTSTRAP__?: {
      csrfToken?: string;
      version?: string;
      mode?: "desktop" | "web";
      gatewayBaseUrl?: string;
      instanceId?: string;
      fp?: string;
      remoteAuthMode?: boolean;
      authUsername?: string;
      authMethod?: "password" | "token" | "local";
    };
    __TAURI_INTERNALS__?: unknown;
  }
}

export function isTauriRuntime(): boolean {
  return typeof window !== "undefined" && Boolean(window.__TAURI_INTERNALS__);
}

let cachedBootstrap: BootstrapConfig | null = null;
let bootstrapRefreshPromise: Promise<BootstrapConfig> | null = null;

export async function refreshBootstrapConfig(): Promise<BootstrapConfig> {
  if (bootstrapRefreshPromise) return bootstrapRefreshPromise;
  bootstrapRefreshPromise = (async () => {
    if (isTauriRuntime()) {
      cachedBootstrap = null;
      return getBootstrapConfig();
    }
    const resp = await fetch("/api/bootstrap", {
      credentials: "same-origin",
      cache: "no-store",
    });
    if (!resp.ok) {
      throw new Error(`Bootstrap refresh failed (${resp.status})`);
    }
    const data = (await resp.json()) as {
      csrfToken: string;
      version: string;
      instanceId?: string;
      fp?: string;
      remoteAuthMode?: boolean;
      authUsername?: string;
      authMethod?: "password" | "token" | "local";
    };
    const next: BootstrapConfig = {
      mode: "web",
      baseUrl: "",
      csrfToken: data.csrfToken,
      version: data.version || "0.5.6",
      instanceId: data.instanceId,
      fp: data.fp,
      remoteAuthMode: data.remoteAuthMode,
      authUsername: data.authUsername,
      authMethod: data.authMethod,
    };
    cachedBootstrap = next;
    if (typeof window !== "undefined" && window.__WCTX_BOOTSTRAP__) {
      window.__WCTX_BOOTSTRAP__.csrfToken = next.csrfToken;
      window.__WCTX_BOOTSTRAP__.version = next.version;
      window.__WCTX_BOOTSTRAP__.instanceId = next.instanceId;
      window.__WCTX_BOOTSTRAP__.fp = next.fp;
      window.__WCTX_BOOTSTRAP__.remoteAuthMode = next.remoteAuthMode;
      window.__WCTX_BOOTSTRAP__.authUsername = next.authUsername;
      window.__WCTX_BOOTSTRAP__.authMethod = next.authMethod;
    }
    return next;
  })().finally(() => {
    bootstrapRefreshPromise = null;
  });
  return bootstrapRefreshPromise;
}

export async function getBootstrapConfig(): Promise<BootstrapConfig> {
  if (cachedBootstrap) return cachedBootstrap;

  if (isTauriRuntime()) {
    const { invoke } = await import("@tauri-apps/api/core");
    let cfg: { baseUrl: string; adminToken: string; version?: string } | null = null;
    let lastErr: unknown = null;
    const deadline = Date.now() + 15000;
    while (Date.now() < deadline) {
      try {
        cfg = await invoke<{
          baseUrl: string;
          adminToken: string;
          version?: string;
        }>("get_bootstrap_config");
        break;
      } catch (err) {
        lastErr = err;
        await new Promise((r) => setTimeout(r, 120));
      }
    }
    if (!cfg) {
      throw new Error(lastErr instanceof Error ? lastErr.message : String(lastErr || "Sidecar initialization timed out"));
    }
    const tok = (cfg.adminToken || "").trim();
    const isAdminSecret = tok.startsWith("adm_");
    cachedBootstrap = {
      mode: "desktop",
      baseUrl: cfg.baseUrl.replace(/\/+$/, ""),
      adminToken: isAdminSecret ? tok : undefined,
      csrfToken: isAdminSecret ? undefined : tok,
      version: cfg.version || "0.5.6",
    };
    return cachedBootstrap;
  }

  const injected = typeof window !== "undefined" ? window.__WCTX_BOOTSTRAP__ : undefined;
  if (injected?.csrfToken) {
    cachedBootstrap = {
      mode: "web",
      baseUrl: "",
      csrfToken: injected.csrfToken,
      version: injected.version || "0.5.6",
      instanceId: injected.instanceId,
      fp: injected.fp,
      remoteAuthMode: injected.remoteAuthMode,
      authUsername: injected.authUsername,
      authMethod: injected.authMethod,
    };
    return cachedBootstrap;
  }

  const resp = await fetch("/api/bootstrap", { credentials: "same-origin" });
  if (!resp.ok) {
    throw new Error(`Bootstrap failed (${resp.status})`);
  }
  const data = (await resp.json()) as {
    csrfToken: string;
    version: string;
    instanceId?: string;
    fp?: string;
    remoteAuthMode?: boolean;
    authUsername?: string;
    authMethod?: "password" | "token" | "local";
  };
  cachedBootstrap = {
    mode: "web",
    baseUrl: "",
    csrfToken: data.csrfToken,
    version: data.version || "0.5.6",
    instanceId: data.instanceId,
    fp: data.fp,
    remoteAuthMode: data.remoteAuthMode,
    authUsername: data.authUsername,
    authMethod: data.authMethod,
  };
  return cachedBootstrap;
}

export async function pickNativeDirectory(title = "选择知识库文件夹"): Promise<string | null> {
  if (!isTauriRuntime()) return null;
  const { open } = await import("@tauri-apps/plugin-dialog");
  const selected = await open({
    directory: true,
    multiple: false,
    title,
  });
  if (typeof selected === "string" && selected.trim()) {
    return selected.trim();
  }
  return null;
}

export async function subscribeNativeFileDrop(
  onDropPaths: (paths: string[]) => void,
): Promise<() => void> {
  if (!isTauriRuntime()) return () => {};
  try {
    const { getCurrentWebview } = await import("@tauri-apps/api/webview");
    const unlisten = await getCurrentWebview().onDragDropEvent((event) => {
      if (event.payload.type === "drop" && Array.isArray(event.payload.paths) && event.payload.paths.length > 0) {
        onDropPaths(event.payload.paths);
      }
    });
    return unlisten;
  } catch {
    return () => {};
  }
}

export async function openNativeDirectory(path: string): Promise<boolean> {
  if (!isTauriRuntime() || !path.trim()) return false;
  try {
    const { invoke } = await import("@tauri-apps/api/core");
    await invoke("open_directory", { path: path.trim() });
    return true;
  } catch {
    return false;
  }
}

function legacyCopy(text: string): boolean {
  if (typeof document === "undefined" || !document.body) return false;
  const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const field = document.createElement("textarea");
  field.value = text;
  field.setAttribute("readonly", "");
  field.style.cssText = "position:fixed;inset-block-start:0;opacity:0";
  document.body.append(field);
  field.select();
  try {
    field.setSelectionRange(0, text.length);
  } catch {
    // ignore on browsers without setSelectionRange
  }
  try {
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    field.remove();
    previousFocus?.focus({ preventScroll: true });
  }
}

export async function copyToClipboard(text: string): Promise<boolean> {
  if (!text) return false;
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      return legacyCopy(text);
    }
  }
  // Plain HTTP (non-localhost) lacks navigator.clipboard; run execCommand synchronously inside click gesture
  return legacyCopy(text);
}

export interface AppUpdateInfo {
  version: string;
  currentVersion: string;
  date?: string;
  body?: string;
  isWeb?: boolean;
  canAutoInstall?: boolean;
  canRestart?: boolean;
  installMethod?: string;
  reason?: string;
  manualCommand?: string;
}

export interface UpdateProgress {
  phase: "downloading" | "installing" | "restarting" | "restart_required";
  downloaded: number;
  total?: number;
  percent?: number;
  message?: string;
}

export interface AppUpdateHandle extends AppUpdateInfo {
  install: (onProgress?: (progress: UpdateProgress) => void) => Promise<void>;
  close: () => Promise<void>;
}

async function webUpdateRequest<T>(
  path: string,
  init?: RequestInit,
  timeoutMs = 15000,
): Promise<{ ok: boolean; status: number; data: T | null; error?: string }> {
  const buildHeaders = (boot: BootstrapConfig): Record<string, string> => {
    const headers: Record<string, string> = { ...(init?.headers as Record<string, string> | undefined) };
    if (boot.adminToken) {
      headers["X-WCTX-Admin-Token"] = boot.adminToken;
    } else if (boot.csrfToken) {
      headers["X-WCTX-CSRF"] = boot.csrfToken;
    }
    return headers;
  };
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(new Error(`Request timed out after ${timeoutMs}ms`)), timeoutMs);
  try {
    let boot = await getBootstrapConfig();
    let resp = await fetch(`${boot.baseUrl || ""}${path}`, {
      ...init,
      headers: buildHeaders(boot),
      cache: "no-store",
      signal: ctrl.signal,
    });
    let text = await resp.text();
    if (isStaleCsrfError(resp.status, text)) {
      boot = await refreshBootstrapConfig();
      resp = await fetch(`${boot.baseUrl || ""}${path}`, {
        ...init,
        headers: buildHeaders(boot),
        cache: "no-store",
        signal: ctrl.signal,
      });
      text = await resp.text();
    }
    let parsed: unknown = null;
    try {
      parsed = text ? JSON.parse(text) : null;
    } catch {
      parsed = null;
    }
    if (!resp.ok) {
      const errMsg =
        parsed && typeof parsed === "object" && "error" in parsed
          ? String((parsed as { error?: unknown }).error || resp.statusText)
          : text || resp.statusText;
      return { ok: false, status: resp.status, data: null, error: errMsg };
    }
    return { ok: true, status: resp.status, data: parsed as T };
  } finally {
    clearTimeout(timer);
  }
}

async function waitForWebServerRestart(
  targetVersion: string,
  previousCsrfToken?: string,
  previousInstanceId?: string,
  timeoutMs = 60000,
): Promise<void> {
  const boot = await getBootstrapConfig();
  const base = boot.baseUrl || "";
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 1000));
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 4000);
    try {
      const resp = await fetch(`${base}/api/bootstrap`, {
        cache: "no-store",
        signal: ctrl.signal,
      });
      if (resp.ok) {
        const data = (await resp.json()) as {
          version?: string;
          csrfToken?: string;
          instanceId?: string;
        };
        if (isServerRestarted(data, targetVersion, previousCsrfToken, previousInstanceId)) {
          window.location.reload();
          return;
        }
      }
    } catch {
      // Expected while the server exits and execs into the new version.
    } finally {
      clearTimeout(timer);
    }
  }
  throw new Error("服务重启超时，请检查后台进程日志后手动刷新页面");
}

export async function checkForAppUpdate(options?: {
  force?: boolean;
}): Promise<AppUpdateHandle | null> {
  if (!isTauriRuntime()) {
    const initialBoot = await getBootstrapConfig();
    const res = await webUpdateRequest<WebUpdateCheckResponse>(
      `/api/update/check${options?.force ? "?force=1" : ""}`,
      undefined,
      18000,
    );
    if (!res.ok || !res.data) {
      throw new Error(res.error || "检查更新失败");
    }
    const info = res.data;
    if (!info.supported || !info.available) return null;

    return {
      version: info.latest_version,
      currentVersion: info.current_version,
      date: info.date || undefined,
      body: info.notes || undefined,
      isWeb: true,
      canAutoInstall: info.can_auto_install,
      canRestart: info.can_restart,
      installMethod: info.install_method,
      reason: info.reason || undefined,
      manualCommand: info.manual_command || undefined,
      close: async () => {},
      install: async (onProgress) => {
        if (!info.can_auto_install) {
          throw new Error(info.reason || "当前环境不支持一键自动更新，请使用下方手动命令更新");
        }
        onProgress?.({ phase: "downloading", downloaded: 0, percent: 0 });
        const startRes = await webUpdateRequest<{ ok: boolean; status: WebUpdateStatus }>(
          "/api/update/install",
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ version: info.latest_version }),
          },
          15000,
        );
        if (!startRes.ok) {
          throw new Error(startRes.error || "启动更新任务失败");
        }

        const deadline = Date.now() + 4 * 60 * 1000;
        let sawRestart = false;
        while (Date.now() < deadline) {
          await new Promise((r) => setTimeout(r, 600));
          let statusRes: { ok: boolean; status: number; data: WebUpdateStatus | null; error?: string };
          try {
            statusRes = await webUpdateRequest<WebUpdateStatus>("/api/update/status", undefined, 8000);
          } catch {
            // Network drop during status polling likely means the server has started restarting.
            sawRestart = true;
            break;
          }
          if (!statusRes.ok || !statusRes.data) {
            if (statusRes.status >= 500 || statusRes.status === 0) {
              sawRestart = true;
              break;
            }
            throw new Error(statusRes.error || "获取更新进度失败");
          }
          const st = statusRes.data;
          if (st.phase === "downloading") {
            onProgress?.({
              phase: "downloading",
              downloaded: st.downloaded || 0,
              total: st.total > 0 ? st.total : undefined,
              percent: typeof st.percent === "number" ? st.percent : undefined,
              message: st.message || undefined,
            });
          } else if (st.phase === "installing") {
            onProgress?.({
              phase: "installing",
              downloaded: st.downloaded || 0,
              total: st.total > 0 ? st.total : undefined,
              percent: typeof st.percent === "number" ? st.percent : 100,
              message: st.message || undefined,
            });
          } else if (st.phase === "restarting") {
            sawRestart = true;
            break;
          } else if (st.phase === "installed_restart_required") {
            onProgress?.({
              phase: "restart_required",
              downloaded: st.downloaded || 0,
              total: st.total > 0 ? st.total : undefined,
              percent: 100,
              message: st.message || "新版本已安装完成，请手动重启 wiki-context 服务使新版本生效。",
            });
            return;
          } else if (st.phase === "failed") {
            throw new Error(st.error || "更新安装失败");
          }
        }

        if (!sawRestart) {
          throw new Error("更新超时，请检查后台日志");
        }
        onProgress?.({
          phase: "restarting",
          downloaded: 0,
          percent: 100,
          message: "正在重启服务并重新连接...",
        });
        await waitForWebServerRestart(
          info.latest_version,
          initialBoot.csrfToken,
          initialBoot.instanceId,
          60000,
        );
      },
    };
  }

  const { check } = await import("@tauri-apps/plugin-updater");
  const update = await check({ timeout: 15000 });
  if (!update) return null;

  return {
    version: update.version,
    currentVersion: update.currentVersion,
    date: update.date,
    body: update.body,
    close: async () => {
      try {
        await update.close();
      } catch {
        // ignore double-close
      }
    },
    install: async (onProgress) => {
      let downloaded = 0;
      let total: number | undefined;
      onProgress?.({ phase: "downloading", downloaded: 0, total, percent: 0 });
      await update.download((event) => {
        if (event.event === "Started") {
          total = event.data.contentLength;
          onProgress?.({
            phase: "downloading",
            downloaded: 0,
            total,
            percent: total ? 0 : undefined,
          });
        } else if (event.event === "Progress") {
          downloaded += event.data.chunkLength;
          const pct = total && total > 0 ? Math.min(99, Math.round((downloaded / total) * 100)) : undefined;
          onProgress?.({
            phase: "downloading",
            downloaded,
            total,
            percent: pct,
          });
        } else if (event.event === "Finished") {
          onProgress?.({
            phase: "downloading",
            downloaded,
            total,
            percent: 100,
          });
        }
      });

      onProgress?.({ phase: "installing", downloaded, total, percent: 100 });
      const { invoke } = await import("@tauri-apps/api/core");
      await invoke("prepare_for_update");
      try {
        await update.install();
      } catch (err) {
        try {
          await invoke("cancel_update_preparation");
        } catch {
          // best-effort rollback
        }
        throw err;
      }
      const { relaunch } = await import("@tauri-apps/plugin-process");
      await relaunch();
    },
  };
}

export interface CitationWindowParams {
  vault_id: string;
  vault_name?: string;
  source: string;
  heading?: string;
  line_start?: number | null;
  line_end?: number | null;
  page_num?: number | null;
  n?: number;
  errata?: string[];
  origin_sources?: string[];
}

function stableCitationWindowLabel(params: CitationWindowParams): string {
  const seed = `${params.vault_id}|${params.source}|${params.page_num ?? ""}|${params.line_start ?? ""}|${params.line_end ?? ""}`;
  let h = 2166136261;
  for (let i = 0; i < seed.length; i += 1) {
    h ^= seed.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return `citation-${(h >>> 0).toString(36)}`;
}

export async function openCitationViewerWindow(params: CitationWindowParams): Promise<boolean> {
  const qs = new URLSearchParams();
  qs.set("view", "citation");
  qs.set("vault_id", params.vault_id);
  if (params.vault_name) qs.set("vault_name", params.vault_name);
  qs.set("source", params.source);
  if (params.heading) qs.set("heading", params.heading);
  if (params.line_start !== null && params.line_start !== undefined) {
    qs.set("line_start", String(params.line_start));
  }
  if (params.line_end !== null && params.line_end !== undefined) {
    qs.set("line_end", String(params.line_end));
  }
  if (params.page_num !== null && params.page_num !== undefined) {
    qs.set("page_num", String(params.page_num));
  }
  if (params.n !== undefined && Number.isInteger(params.n)) {
    qs.set("n", String(params.n));
  }
  if (params.errata && params.errata.length > 0) {
    qs.set("errata", JSON.stringify(params.errata.slice(0, 10)));
  }
  if (params.origin_sources && params.origin_sources.length > 0) {
    qs.set("origin_sources", JSON.stringify(params.origin_sources.slice(0, 8)));
  }

  const label = stableCitationWindowLabel(params);
  const srcName = params.source.split("/").pop() || params.source;
  const loc =
    params.page_num !== null && params.page_num !== undefined
      ? `第 ${Number(params.page_num) + 1} 页`
      : params.line_start !== null && params.line_start !== undefined
        ? `L${params.line_start}${params.line_end ? `-${params.line_end}` : ""}`
        : "";
  const title = `${params.n ? `[${params.n}] ` : ""}${srcName}${loc ? ` (${loc})` : ""} · 原文查看`;

  if (isTauriRuntime()) {
    try {
      const { invoke } = await import("@tauri-apps/api/core");
      await invoke("open_citation_window", {
        label,
        title,
        url: `index.html?${qs.toString()}`,
      });
      return true;
    } catch {
      return false;
    }
  }

  if (typeof window === "undefined") return false;
  const win = window.open(
    `?${qs.toString()}`,
    label,
    "width=960,height=760,resizable=yes,scrollbars=yes",
  );
  return Boolean(win);
}

export async function openImaAuthWindow(
  onCaptured: (creds: { clientId: string; apiKey: string }) => void,
): Promise<{ mode: "desktop" | "web"; unlisten: () => void }> {
  if (isTauriRuntime()) {
    const [{ invoke }, { listen }] = await Promise.all([
      import("@tauri-apps/api/core"),
      import("@tauri-apps/api/event"),
    ]);
    const unlisten = await listen<{
      clientId?: string;
      apiKey?: string;
      client_id?: string;
      api_key?: string;
    }>(
      "ima-auth-credentials",
      (event) => {
        const cid = String(event.payload?.clientId || event.payload?.client_id || "").trim();
        const key = String(event.payload?.apiKey || event.payload?.api_key || "").trim();
        if (cid && key) {
          onCaptured({ clientId: cid, apiKey: key });
        }
      },
    );
    await invoke("open_ima_auth_window");
    return { mode: "desktop", unlisten };
  }
  if (typeof window !== "undefined") {
    window.open("https://ima.qq.com/agent-interface", "_blank", "noopener,noreferrer");
  }
  return { mode: "web", unlisten: () => {} };
}

export const MAX_EXPORT_REPORT_BYTES = 16 * 1024 * 1024;

export interface SaveExportedFileResult {
  saved: boolean;
  cancelled?: boolean;
  path?: string;
}

export type ExportArtifactFormat = "md" | "docx" | "xlsx" | "pptx";

export async function saveExportedFile(
  blob: Blob,
  filename: string,
  format: ExportArtifactFormat,
): Promise<SaveExportedFileResult> {
  if (blob.size <= 0) {
    throw new Error("导出内容为空，无法保存");
  }
  if (blob.size > MAX_EXPORT_REPORT_BYTES) {
    throw new Error("导出文件超过 16 MiB 上限，无法保存");
  }
  if (isTauriRuntime()) {
    const bytes = new Uint8Array(await blob.arrayBuffer());
    const { invoke } = await import("@tauri-apps/api/core");
    const savedPath = await invoke<string | null>("save_exported_report", bytes, {
      headers: {
        "x-default-name": encodeURIComponent(filename),
        "x-ext": format,
      },
    });
    if (!savedPath) {
      return { saved: false, cancelled: true };
    }
    return { saved: true, path: savedPath };
  }

  if (typeof document === "undefined") {
    return { saved: false };
  }
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 2000);
  return { saved: true };
}

