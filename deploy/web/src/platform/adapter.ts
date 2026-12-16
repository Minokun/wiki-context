import type { BootstrapConfig } from "../types";

declare global {
  interface Window {
    __WCTX_BOOTSTRAP__?: {
      csrfToken?: string;
      version?: string;
      mode?: "desktop" | "web";
      gatewayBaseUrl?: string;
      instanceId?: string;
      fp?: string;
    };
    __TAURI_INTERNALS__?: unknown;
  }
}

export function isTauriRuntime(): boolean {
  return typeof window !== "undefined" && Boolean(window.__TAURI_INTERNALS__);
}

let cachedBootstrap: BootstrapConfig | null = null;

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
  };
  cachedBootstrap = {
    mode: "web",
    baseUrl: "",
    csrfToken: data.csrfToken,
    version: data.version || "0.5.6",
    instanceId: data.instanceId,
    fp: data.fp,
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
}

export interface UpdateProgress {
  phase: "downloading" | "installing";
  downloaded: number;
  total?: number;
  percent?: number;
}

export interface AppUpdateHandle extends AppUpdateInfo {
  install: (onProgress?: (progress: UpdateProgress) => void) => Promise<void>;
  close: () => Promise<void>;
}

export async function checkForAppUpdate(): Promise<AppUpdateHandle | null> {
  if (!isTauriRuntime()) return null;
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
      await update.install();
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

