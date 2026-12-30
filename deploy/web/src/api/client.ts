import {
  getBootstrapConfig,
  isTauriRuntime,
  refreshBootstrapConfig,
  type ExportArtifactFormat,
} from "../platform/adapter";
import { isStaleCsrfError } from "../utils/csrf";
import { buildMemoryListQuery, type MemoryListTemporalParams } from "../utils/memoryHelpers";

export { isStaleCsrfError };
export type { MemoryListTemporalParams };
import type {
  GroupVaultMap,
  AgentArtifactEvent,
  AgentCitation,
  AgentConversationDetail,
  AgentConversationSummary,
  AgentToolStep,
  AssistantCitation,
  AssistantConfigResponse,
  AssistantDoneMeta,
  AsyncJobRecord,
  CitationReadResponse,
  ClientMcpTopology,
  DingTalkConnectPayload,
  DingTalkGroupsResponse,
  DingTalkLoginStatusResponse,
  DingTalkMinutesPreviewResponse,
  DingTalkPrivacyPayload,
  DingTalkPrivacyResponse,
  DingTalkStatusResponse,
  DingTalkSyncInterval,
  DingTalkWikiSpace,
  DoctorResponse,
  FeishuNodeItem,
  FeishuQrLoginStatusResponse,
  FeishuSpaceItem,
  FeishuStatusResponse,
  ImaKbItem,
  ImaStatusResponse,
  ImportContentResponse,
  ImportUrlResponse,
  IpAccessPolicy,
  IpAccessResponse,
  LlmCompilerStatus,
  LlmEgressPolicy,
  LogInvocation,
  LogStatsResponse,
  McpEngineStatus,
  MemoryAutofillResult,
  MemoryConflictRecord,
  MemoryCoreInfo,
  MemoryDreamReport,
  MemoryItem,
  MemoryLintReport,
  MemoryPortraitInfo,
  MemoryPortraitReport,
  MemoryProjectInfo,
  NasBrowseEntry,
  NasStatusResponse,
  NetworkDiscoveryResponse,
  SvnBrowseEntry,
  SvnStatusResponse,
  OfficePreviewResponse,
  OverviewResponse,
  ResearchPlan,
  ResearchPlanResponse,
  RpPreviewResponse,
  TokenRecord,
  VisualCandidate,
  WebUpdateCheckResponse,
  WebUpdateStatus,
  WorkspaceBlock,
  WorkspaceDiffHunk,
  WorkspaceState,
} from "../types";

async function authHeaders(extra?: Record<string, string>): Promise<Record<string, string>> {
  const boot = await getBootstrapConfig();
  const h: Record<string, string> = { ...(extra || {}) };
  if (boot.adminToken) {
    h["X-WCTX-Admin-Token"] = boot.adminToken;
  } else if (boot.csrfToken) {
    h["X-WCTX-CSRF"] = boot.csrfToken;
  }
  return h;
}

async function authFetch(
  pathOrUrl: string,
  init: RequestInit,
  extraHeaders?: Record<string, string>,
  options?: RequestOptions,
): Promise<Response> {
  const resolveUrl = (baseUrl: string) =>
    /^https?:\/\//i.test(pathOrUrl)
      ? pathOrUrl
      : `${baseUrl}${pathOrUrl.startsWith("/") ? pathOrUrl : `/${pathOrUrl}`}`;

  let boot = await getBootstrapConfig();
  let headers = await authHeaders(extraHeaders);
  let resp = await fetchWithOptions(resolveUrl(boot.baseUrl), { ...init, headers }, options);
  if (resp.status === 403) {
    const peekText = await resp.clone().text().catch(() => "");
    if (isStaleCsrfError(resp.status, peekText)) {
      boot = await refreshBootstrapConfig();
      headers = await authHeaders(extraHeaders);
      resp = await fetchWithOptions(resolveUrl(boot.baseUrl), { ...init, headers }, options);
    }
  }
  if (
    resp.status === 401 &&
    !isTauriRuntime() &&
    boot.remoteAuthMode &&
    typeof window !== "undefined"
  ) {
    window.location.assign("/");
  }
  return resp;
}

export interface RequestOptions {
  timeoutMs?: number;
  signal?: AbortSignal;
}

export interface ProbeRequestOptions extends RequestOptions {
  skipRemoteProbe?: boolean;
}

async function fetchWithOptions(
  url: string,
  init: RequestInit,
  options?: RequestOptions,
): Promise<Response> {
  const timeoutMs = options?.timeoutMs;
  const outerSignal = options?.signal;
  if (!outerSignal && (!timeoutMs || timeoutMs <= 0)) {
    return fetch(url, init);
  }
  const ctrl = new AbortController();
  let timedOut = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const onOuterAbort = () => {
    ctrl.abort(outerSignal?.reason);
  };
  if (outerSignal) {
    if (outerSignal.aborted) {
      ctrl.abort(outerSignal.reason);
    } else {
      outerSignal.addEventListener("abort", onOuterAbort, { once: true });
    }
  }
  if (timeoutMs && timeoutMs > 0) {
    timer = setTimeout(() => {
      timedOut = true;
      ctrl.abort(new Error(`Request timed out after ${timeoutMs}ms`));
    }, timeoutMs);
  }
  try {
    return await fetch(url, { ...init, signal: ctrl.signal });
  } catch (err) {
    if (timedOut) {
      throw new Error(`Request timed out after ${timeoutMs}ms`);
    }
    throw err;
  } finally {
    if (timer !== undefined) clearTimeout(timer);
    if (outerSignal) outerSignal.removeEventListener("abort", onOuterAbort);
  }
}

export function parseContentDispositionFilename(header: string | null): string | null {
  if (!header) return null;
  const starMatch = header.match(/filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)/i);
  if (starMatch && starMatch[1]) {
    const raw = starMatch[1].trim().replace(/^["']|["']$/g, "");
    try {
      const decoded = decodeURIComponent(raw).split(/[/\\]/).pop()?.trim();
      if (decoded) return decoded;
    } catch {
      // fall through to quoted filename
    }
  }
  const quotedMatch = header.match(/filename\s*=\s*"([^"]+)"/i);
  if (quotedMatch && quotedMatch[1]) {
    const clean = quotedMatch[1].split(/[/\\]/).pop()?.trim();
    if (clean) return clean;
  }
  const plainMatch = header.match(/filename\s*=\s*([^;\s]+)/i);
  if (plainMatch && plainMatch[1]) {
    const clean = plainMatch[1].trim().replace(/^["']|["']$/g, "").split(/[/\\]/).pop()?.trim();
    if (clean) return clean;
  }
  return null;
}

async function requestJson<T>(
  path: string,
  body?: unknown,
  options?: RequestOptions,
): Promise<T> {
  const isPost = body !== undefined;
  const resp = await authFetch(
    path,
    {
      method: isPost ? "POST" : "GET",
      body: isPost ? JSON.stringify(body) : undefined,
    },
    isPost ? { "Content-Type": "application/json" } : undefined,
    options,
  );
  const text = await resp.text();
  let parsed: unknown = {};
  try {
    parsed = text ? JSON.parse(text) : {};
  } catch {
    parsed = { error: text || `HTTP ${resp.status}` };
  }
  if (!resp.ok) {
    const errMsg = (parsed as { error?: string })?.error || `HTTP ${resp.status}`;
    throw new Error(errMsg);
  }
  return parsed as T;
}

export class WorkspaceConflictError extends Error {
  status: number;
  latestRev?: number;
  workspace?: WorkspaceState;

  constructor(message: string, latestRev?: number, workspace?: WorkspaceState) {
    super(message);
    this.name = "WorkspaceConflictError";
    this.status = 409;
    this.latestRev = latestRev;
    this.workspace = workspace;
  }
}

async function requestWorkspaceJson<T>(
  path: string,
  body?: unknown,
  options?: RequestOptions,
): Promise<T> {
  const isPost = body !== undefined;
  const resp = await authFetch(
    path,
    {
      method: isPost ? "POST" : "GET",
      body: isPost ? JSON.stringify(body) : undefined,
    },
    isPost ? { "Content-Type": "application/json" } : undefined,
    options,
  );
  const text = await resp.text();
  let parsed: Record<string, unknown> = {};
  try {
    parsed = text ? (JSON.parse(text) as Record<string, unknown>) : {};
  } catch {
    parsed = { error: text || `HTTP ${resp.status}` };
  }
  if (resp.status === 409) {
    const latest =
      typeof parsed.latest_rev === "number"
        ? parsed.latest_rev
        : typeof parsed.rev === "number"
          ? parsed.rev
          : undefined;
    const ws =
      parsed.workspace && typeof parsed.workspace === "object"
        ? (parsed.workspace as WorkspaceState)
        : undefined;
    const msg =
      (typeof parsed.error === "string" && parsed.error) ||
      `文档版本冲突（最新 rev=${latest ?? "?"}），请刷新后重试`;
    throw new WorkspaceConflictError(msg, latest, ws);
  }
  if (!resp.ok) {
    const errMsg = (typeof parsed.error === "string" && parsed.error) || `HTTP ${resp.status}`;
    throw new Error(errMsg);
  }
  return parsed as T;
}

export const api = {
  overview: (options?: ProbeRequestOptions) =>
    requestJson<OverviewResponse>(
      options?.skipRemoteProbe ? "/api/overview?skip_remote_probe=1" : "/api/overview",
      undefined,
      options,
    ),
  doctor: () => requestJson<DoctorResponse>("/api/doctor"),

  // Filesystem browser
  fsList: (path = "") =>
    requestJson<{
      current: string;
      parent: string;
      file_count_here: number;
      directories: { name: string; path: string; is_vault: boolean }[];
      shortcuts: { label: string; path: string }[];
    }>(`/api/fs/list?path=${encodeURIComponent(path)}`),
  fsInspect: (path: string) =>
    requestJson<{
      kind: string;
      path: string;
      suggested_name: string;
      suggested_id: string;
      detected_layout: string;
      recommended_storage_mode?: "managed" | "in_place";
      storage_mode?: "managed" | "in_place";
      sources_path?: string;
      file_count: number;
      loose_total?: number;
      warnings?: string[];
    }>("/api/fs/inspect", { path }),
  fsMkdir: (parent: string, name: string) =>
    requestJson<{ created: string }>("/api/fs/mkdir", { parent, name }),

  // Vaults & Sync / Compile Jobs
  onboardVault: (payload: {
    path: string;
    vault_id?: string;
    name?: string;
    layout?: string;
    storage_mode?: "auto" | "managed" | "in_place";
    auto_compile?: boolean;
  }) =>
    requestJson<{
      vault_id: string;
      storage_mode?: "managed" | "in_place";
      workspace_path?: string;
      sources_path?: string;
      uncompiled_count?: number;
      llm_ready?: boolean;
      compile_job?: AsyncJobRecord | null;
    }>("/api/vaults/onboard", payload),
  importFolder: (payload: { vault_id: string; external_folder: string; target_subfolder?: string }) =>
    requestJson<{
      vault_id: string;
      mode?: "mount" | "copy";
      mounted?: boolean;
      mount_name?: string;
      copied_count: number;
      llm_ready?: boolean;
      compile_job?: AsyncJobRecord | null;
    }>("/api/vaults/import-folder", payload),
  mountFolder: (payload: { vault_id: string; external_folder: string; mount_name?: string }) =>
    requestJson<{
      vault_id: string;
      mounted: boolean;
      mount_name: string;
      external_folder: string;
      target_subfolder: string;
      llm_ready?: boolean;
      compile_job?: AsyncJobRecord | null;
    }>("/api/vaults/mount-folder", payload),
  unmountFolder: (payload: { vault_id: string; mount_name: string; purge_mirrors?: boolean }) =>
    requestJson<{
      vault_id: string;
      unmounted: boolean;
      mount_name: string;
      purged_mirrors: number;
    }>("/api/vaults/unmount-folder", payload),
  relinkVault: (payload: { vault_id: string; new_source_dir: string; mount_name?: string }) =>
    requestJson<{
      vault_id: string;
      mount_name: string;
      old_path: string;
      new_path: string;
    }>("/api/vaults/relink", payload),
  syncVaultAsync: (vault_id: string, force = false) =>
    requestJson<AsyncJobRecord>("/api/vaults/sync", {
      vault_id,
      force,
      async: true,
    }),
  compileVaultAsync: (vault_id: string, max_items?: number) =>
    requestJson<AsyncJobRecord>("/api/vaults/compile", {
      vault_id,
      ...(max_items !== undefined ? { max_items } : {}),
    }),
  getCompilePlan: (vault_id: string) =>
    requestJson<{
      vault_id: string;
      uncompiled_sources: string[];
      stale_pages: string[];
      active_notes: string[];
      uncompiled_count: number;
      stale_count: number;
      cluster_count?: number;
    }>(`/api/vaults/compile-plan?vault_id=${encodeURIComponent(vault_id)}`),
  getJob: (job_id: string) =>
    requestJson<AsyncJobRecord>(`/api/jobs/${encodeURIComponent(job_id)}`),
  cancelJob: (job_id: string) =>
    requestJson<AsyncJobRecord>(`/api/jobs/${encodeURIComponent(job_id)}/cancel`, {}),

  // Built-in AI Compiler Agent & LLM Credentials
  getLlmConfig: () => requestJson<LlmCompilerStatus>("/api/llm/config"),
  saveLlmConfig: (payload: {
    provider?: string;
    protocol?: string;
    base_url?: string;
    model?: string;
    api_key?: string;
    clear_api_key?: boolean;
    auto_compile_on_sync?: boolean;
    max_items_per_run?: number;
    workers?: number;
    max_tokens?: number;
    disable_thinking?: boolean;
    skip_csv?: boolean;
    project_rollup?: boolean;
    supports_vision?: boolean;
    vlm_protocol?: string;
    vlm_base_url?: string;
    vlm_model?: string;
    vlm_api_key?: string;
    clear_vlm_api_key?: boolean;
    ocr_http_url?: string;
    ocr_cmd?: string;
    asr_cmd?: string;
  }) => requestJson<LlmCompilerStatus>("/api/llm/config", payload),
  testLlmConfig: (payload?: {
    provider?: string;
    protocol?: string;
    base_url?: string;
    model?: string;
    api_key?: string;
    disable_thinking?: boolean;
    probe_tools?: boolean;
  }) =>
    requestJson<{
      ok: boolean;
      latency_ms: number;
      reply: string;
      model: string;
      error?: string;
      tool_support?: { supported: boolean; reason?: string; status?: number };
    }>("/api/llm/test", payload || {}),
  watchVault: (vault_id: string, enabled: boolean) =>
    requestJson<{ vault_id: string; watching: boolean }>("/api/vaults/watch", { vault_id, enabled }),
  lintVault: (vault_id: string) =>
    requestJson<{ ok: boolean; error_count: number; warning_count: number; errors: { code: string; file: string; detail: string }[]; warnings: { code: string; file: string; detail: string }[] }>(
      "/api/vaults/lint",
      { vault_id },
    ),
  renameVault: (old_id: string, new_id: string, sync_clients = true) =>
    requestJson<{ old_id: string; new_id: string }>("/api/vaults/rename", { old_id, new_id, sync_clients }),
  removeVault: (vault_id: string, cleanup_workspace = false) =>
    requestJson<{ removed: boolean; workspace_cleaned?: boolean; archived_to?: string }>(
      "/api/vaults/remove",
      { vault_id, cleanup_workspace },
    ),

  // Synonyms
  getSynonyms: (vault_id: string) =>
    requestJson<{ vault_id: string; path: string; groups: { canonical: string[]; aliases: string[] }[] }>(
      `/api/vaults/synonyms?vault_id=${encodeURIComponent(vault_id)}`,
    ),
  saveSynonyms: (vault_id: string, groups: { canonical: string[]; aliases: string[] }[]) =>
    requestJson<{ vault_id: string; count: number; groups: { canonical: string[]; aliases: string[] }[] }>(
      "/api/vaults/synonyms",
      { vault_id, groups },
    ),
  saveDomainProfile: (payload: {
    vault_id: string;
    action?: "save" | "generate" | "unlock";
    domain?: string;
    entity_hints?: string[];
    query_tips?: string;
  }) =>
    requestJson<{
      vault_id: string;
      action: string;
      domain_profile: {
        domain: string;
        entity_hints: string[];
        query_tips: string;
        source?: string;
        locked?: boolean;
        updated_at?: string;
      };
    }>("/api/vaults/domain-profile", payload),

  // Playground
  playgroundInspect: (payload: {
    vault_id: string;
    question: string;
    mode: "wiki_context" | "wiki_search" | "wiki_route";
    principal_spec?: { type: "admin" | "group" | "token"; groups?: string[]; token_id?: string };
    expanded_terms?: string[];
    max_tokens?: number;
  }) => requestJson<Record<string, unknown>>("/api/playground/inspect", payload),

  getAssistantConfig: async (options?: ProbeRequestOptions): Promise<{
    supported: boolean;
    forbidden?: boolean;
    error?: string;
    config: AssistantConfigResponse | null;
  }> => {
    const qs = options?.skipRemoteProbe ? "?skip_remote_probe=1" : "";
    const resp = await authFetch(`/api/assistant/config${qs}`, { method: "GET" }, undefined, options);
    if (resp.status === 404) {
      return { supported: false, config: null };
    }
    const text = await resp.text();
    let parsed: unknown = {};
    try {
      parsed = text ? JSON.parse(text) : {};
    } catch {
      parsed = { error: text || `HTTP ${resp.status}` };
    }
    if (resp.status === 403) {
      return {
        supported: true,
        forbidden: true,
        error: (parsed as { error?: string })?.error || "当前控制台绑定方式下禁止问答",
        config: null,
      };
    }
    if (!resp.ok) {
      throw new Error((parsed as { error?: string })?.error || `HTTP ${resp.status}`);
    }
    return { supported: true, config: parsed as AssistantConfigResponse };
  },

  setAssistantVault: (vault_id: string, enabled: boolean) =>
    requestJson<AssistantConfigResponse>("/api/assistant/config", { vault_id, enabled }),
  confirmRemoteVault: (vault_id: string, confirmed: boolean, also_enable = false) =>
    requestJson<AssistantConfigResponse>("/api/assistant/remote-confirm", {
      vault_id,
      confirmed,
      also_enable,
    }),
  saveRemoteDescription: (vault_id: string, manual_description: string) =>
    requestJson<{ vault_id: string; manual_description: string }>("/api/assistant/remote-description", {
      vault_id,
      manual_description,
    }),
  resetAssistantToolCache: () =>
    requestJson<{ cleared: boolean }>("/api/assistant/reset-tool-cache", {}),
  generateResearchPlan: async (
    payload: { vault_ids: string[]; question: string },
    options?: RequestOptions,
  ): Promise<ResearchPlanResponse> => {
    const resp = await authFetch(
      "/api/assistant/research-plan",
      {
        method: "POST",
        body: JSON.stringify(payload),
      },
      { "Content-Type": "application/json" },
      options,
    );
    const text = await resp.text();
    let parsed: unknown = {};
    try {
      parsed = text ? JSON.parse(text) : {};
    } catch {
      parsed = { error: text || `HTTP ${resp.status}` };
    }
    if (!resp.ok) {
      throw new Error((parsed as { error?: string })?.error || `HTTP ${resp.status}`);
    }
    return parsed as ResearchPlanResponse;
  },
  updateAssistantLlm: (payload: {
    mode: "inherit" | "custom";
    provider?: string;
    protocol?: "openai" | "anthropic";
    base_url?: string;
    model?: string;
    api_key?: string;
    clear_api_key?: boolean;
    max_tokens?: number;
    disable_thinking?: boolean;
    supports_vision?: boolean;
    vlm_mode?: "inherit_compiler" | "reuse_main" | "custom" | "disabled" | string;
    vlm_protocol?: "openai" | "anthropic" | string;
    vlm_base_url?: string;
    vlm_model?: string;
    vlm_api_key?: string;
    clear_vlm_api_key?: boolean;
  }) => requestJson<AssistantConfigResponse>("/api/assistant/llm", payload),
  listAssistantHistory: (limit = 200, q = "") => {
    const qs = new URLSearchParams({ limit: String(limit) });
    if (q.trim()) qs.set("q", q.trim());
    return requestJson<{ conversations: AgentConversationSummary[] }>(
      `/api/assistant/history/list?${qs.toString()}`,
    );
  },
  getAssistantHistory: (conv_id: string) =>
    requestJson<AgentConversationDetail>(
      `/api/assistant/history/get?conv_id=${encodeURIComponent(conv_id)}`,
    ),
  renameAssistantHistory: (conv_id: string, title: string) =>
    requestJson<{ conversation: AgentConversationSummary }>("/api/assistant/history/rename", {
      conv_id,
      title,
    }),
  deleteAssistantHistory: (conv_id: string) =>
    requestJson<{ deleted: boolean; conv_id: string }>("/api/assistant/history/delete", { conv_id }),
  readAssistantCitation: async (payload: {
    vault_id: string;
    source: string;
    start_line?: number | null;
    end_line?: number | null;
    page_num?: number | null;
    mode?: "lines" | "outline";
    full_document?: boolean;
    heading?: string;
  }): Promise<CitationReadResponse> => {
    const resp = await authFetch(
      "/api/assistant/citation-read",
      {
        method: "POST",
        body: JSON.stringify(payload),
      },
      { "Content-Type": "application/json" },
    );
    const text = await resp.text().catch(() => "");
    try {
      const parsed = text ? (JSON.parse(text) as CitationReadResponse) : { status: "invalid" as const };
      return parsed;
    } catch {
      return {
        status: resp.status === 403 ? "unauthorized" : "not_found",
        error: text || `HTTP ${resp.status}`,
      };
    }
  },
  fetchAssistantVisualAssetBlobUrl: async (
    vault_id: string,
    source: string,
    asset: string,
    signal?: AbortSignal,
  ): Promise<string> => {
    const qs = new URLSearchParams({ vault_id, source, asset });
    const resp = await authFetch(`/api/assistant/visual-asset?${qs.toString()}`, {
      method: "GET",
      signal,
    });
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    }
    const blob = await resp.blob();
    return URL.createObjectURL(blob);
  },
  fetchAssistantSourceFileBlobUrl: async (
    vault_id: string,
    source: string,
    signal?: AbortSignal,
  ): Promise<{ url: string; contentType: string }> => {
    const qs = new URLSearchParams({ vault_id, source });
    const resp = await authFetch(`/api/assistant/source-file?${qs.toString()}`, {
      method: "GET",
      signal,
    });
    if (!resp.ok) {
      let msg = `HTTP ${resp.status}`;
      try {
        const errJson = (await resp.json()) as { error?: string };
        if (errJson?.error) msg = errJson.error;
      } catch {
        // ignore non-json body
      }
      throw new Error(msg);
    }
    const contentType = resp.headers.get("Content-Type") || "application/octet-stream";
    const blob = await resp.blob();
    return { url: URL.createObjectURL(blob), contentType };
  },
  fetchAssistantPdfPageBlobUrl: async (
    vault_id: string,
    source: string,
    page_num: number,
    dpi = 150,
    signal?: AbortSignal,
  ): Promise<string> => {
    const qs = new URLSearchParams({
      vault_id,
      source,
      page_num: String(page_num),
      dpi: String(dpi),
    });
    const resp = await authFetch(`/api/assistant/source-pdf-page?${qs.toString()}`, {
      method: "GET",
      signal,
    });
    if (!resp.ok) {
      let msg = `HTTP ${resp.status}`;
      try {
        const errJson = (await resp.json()) as { error?: string };
        if (errJson?.error) msg = errJson.error;
      } catch {
        // ignore non-json body
      }
      throw new Error(msg);
    }
    const blob = await resp.blob();
    return URL.createObjectURL(blob);
  },
  openAssistantSourceFile: (vault_id: string, source: string) =>
    requestJson<{ ok: boolean; file_name?: string }>("/api/assistant/open-source-file", {
      vault_id,
      source,
    }),
  previewRpSource: (payload: { vault_id: string; source: string }) =>
    requestJson<RpPreviewResponse>("/api/assistant/rp-preview", payload),
  fetchRpPageSvgBlobUrl: async (
    vault_id: string,
    source: string,
    page_idx: number,
    panel_states?: Record<string, number>,
    signal?: AbortSignal,
  ): Promise<string> => {
    const qs = new URLSearchParams({
      vault_id,
      source,
      page_idx: String(page_idx),
    });
    if (panel_states && Object.keys(panel_states).length > 0) {
      qs.set("panel_states", JSON.stringify(panel_states));
    }
    const resp = await authFetch(`/api/assistant/rp-page-svg?${qs.toString()}`, {
      method: "GET",
      signal,
    });
    if (!resp.ok) {
      let msg = `HTTP ${resp.status}`;
      try {
        const errJson = (await resp.json()) as { error?: string };
        if (errJson?.error) msg = errJson.error;
      } catch {
        // ignore non-json body
      }
      throw new Error(msg);
    }
    const blob = await resp.blob();
    return URL.createObjectURL(blob);
  },
  downloadRpExport: async (
    vault_id: string,
    source: string,
    format: "html" | "svg",
    page_idx?: number,
  ): Promise<void> => {
    const qs = new URLSearchParams({
      vault_id,
      source,
      format,
    });
    if (page_idx !== undefined) {
      qs.set("page_idx", String(page_idx));
    }
    const resp = await authFetch(`/api/assistant/rp-export?${qs.toString()}`, {
      method: "GET",
    });
    if (!resp.ok) {
      let msg = `HTTP ${resp.status}`;
      try {
        const errJson = (await resp.json()) as { error?: string };
        if (errJson?.error) msg = errJson.error;
      } catch {
        // ignore non-json body
      }
      throw new Error(msg);
    }
    const cd = resp.headers.get("Content-Disposition") || "";
    const utfMatch = cd.match(/filename\*=UTF-8''([^;]+)/i);
    const plainMatch = cd.match(/filename="?([^";]+)"?/i);
    const baseName = source.split("/").pop() || "prototype";
    let filename = `${baseName.replace(/\.rp$/i, "")}.${format}`;
    if (utfMatch?.[1]) {
      try {
        filename = decodeURIComponent(utfMatch[1]);
      } catch {
        filename = utfMatch[1];
      }
    } else if (plainMatch?.[1]) {
      filename = plainMatch[1];
    }
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  },
  saveAssistantNote: (payload: {
    vault_id: string;
    mode: "wiki_note" | "memory";
    title: string;
    question: string;
    answer: string;
    citations?: AgentCitation[];
    memory_kind?: string;
  }) =>
    requestJson<{
      ok: boolean;
      mode: "wiki_note" | "memory";
      vault_id: string;
      title: string;
      path?: string;
      filename?: string;
      note_id?: string;
    }>("/api/assistant/save-note", payload),
  exportAssistantReport: async (payload: {
    title: string;
    question?: string;
    markdown: string;
    citations?: AgentCitation[];
    format: "md" | "docx";
  }): Promise<{ blob: Blob; filename: string }> => {
    const resp = await authFetch(
      "/api/assistant/export-report",
      {
        method: "POST",
        body: JSON.stringify(payload),
      },
      { "Content-Type": "application/json" },
    );
    if (!resp.ok) {
      let msg = `导出失败 (HTTP ${resp.status})`;
      try {
        const errObj = await resp.json();
        if (errObj?.error) msg = String(errObj.error);
      } catch {
        // ignore
      }
      throw new Error(msg);
    }
    const blob = await resp.blob();
    const ext = payload.format === "docx" ? "docx" : "md";
    const parsedName = parseContentDispositionFilename(resp.headers.get("Content-Disposition"));
    const safe =
      (payload.title || "深度研究报告").replace(/[\\/:*?"<>|\s]+/g, "-").slice(0, 60) || "research-report";
    return { blob, filename: parsedName || `${safe}.${ext}` };
  },

  // Document Studio Workspace & Office Preview/Export
  getAssistantWorkspace: (params: { conv_id?: string; ephemeral_ws_id?: string; ws_id?: string }) => {
    const qs = new URLSearchParams();
    if (params.conv_id) qs.set("conv_id", params.conv_id);
    if (params.ephemeral_ws_id) qs.set("ephemeral_ws_id", params.ephemeral_ws_id);
    if (params.ws_id) qs.set("ws_id", params.ws_id);
    return requestWorkspaceJson<WorkspaceState>(`/api/assistant/workspace?${qs.toString()}`);
  },
  saveAssistantWorkspace: (payload: {
    conv_id?: string;
    ephemeral_ws_id?: string;
    ws_id?: string;
    base_rev: number;
    title?: string;
    blocks: WorkspaceBlock[];
  }) => requestWorkspaceJson<WorkspaceState>("/api/assistant/workspace/save", payload),
  applyWorkspaceDiffAction: (payload: {
    conv_id?: string;
    ephemeral_ws_id?: string;
    ws_id?: string;
    hunk_id: string;
    action: "accept" | "reject";
    base_rev: number;
  }) => requestWorkspaceJson<WorkspaceState>("/api/assistant/workspace/diff-action", payload),
  rollbackAssistantWorkspace: (payload: {
    conv_id?: string;
    ephemeral_ws_id?: string;
    ws_id?: string;
    target_rev: number;
    base_rev?: number;
  }) => requestWorkspaceJson<WorkspaceState>("/api/assistant/workspace/rollback", payload),
  importTurnToWorkspace: (payload: {
    conv_id?: string;
    ephemeral_ws_id?: string;
    ws_id?: string;
    title?: string;
    question?: string;
    answer: string;
    citations?: AgentCitation[];
    vault_ids?: string[];
  }) => requestWorkspaceJson<WorkspaceState>("/api/assistant/workspace/import-turn", payload),
  saveWorkspaceToWiki: (payload: {
    conv_id?: string;
    ephemeral_ws_id?: string;
    ws_id?: string;
    vault_id: string;
    relative_path?: string;
    title?: string;
    artifact_id?: string;
    artifact_ext?: string;
    content?: string;
    overwrite?: boolean;
  }) =>
    requestWorkspaceJson<{
      ok: boolean;
      vault_id?: string;
      path?: string;
      filename?: string;
    }>("/api/assistant/workspace/save-wiki", payload),
  closeEphemeralWorkspace: async (ephemeral_ws_id: string, keepalive = false): Promise<void> => {
    const clean = ephemeral_ws_id.trim();
    if (!clean) return;
    await authFetch(
      "/api/assistant/workspace/close-ephemeral",
      {
        method: "POST",
        body: JSON.stringify({ ephemeral_ws_id: clean }),
        keepalive,
      },
      { "Content-Type": "application/json" },
    ).catch(() => undefined);
  },
  previewOfficeArtifact: (payload: {
    conv_id?: string;
    ephemeral_ws_id?: string;
    ws_id?: string;
    artifact_id?: string;
    aid?: string;
    vault_id?: string;
    source?: string;
  }) => requestWorkspaceJson<OfficePreviewResponse>("/api/assistant/office-preview", payload),
  fetchWorkspacePreviewBlobUrl: async (
    previewUrl: string,
    signal?: AbortSignal,
  ): Promise<string> => {
    const resp = await authFetch(previewUrl, {
      method: "GET",
      signal,
    });
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    }
    const blob = await resp.blob();
    return URL.createObjectURL(blob);
  },
  exportAssistantArtifact: async (payload: {
    conv_id?: string;
    ephemeral_ws_id?: string;
    ws_id?: string;
    artifact_id?: string;
    aid?: string;
    title?: string;
    markdown?: string;
    blocks?: WorkspaceBlock[];
    citations?: AgentCitation[];
    format: ExportArtifactFormat;
  }): Promise<{ blob: Blob; filename: string }> => {
    const resp = await authFetch(
      "/api/assistant/export-artifact",
      {
        method: "POST",
        body: JSON.stringify(payload),
      },
      { "Content-Type": "application/json" },
    );
    if (!resp.ok) {
      let msg = `导出失败 (HTTP ${resp.status})`;
      try {
        const errObj = await resp.json();
        if (errObj?.error) msg = String(errObj.error);
      } catch {
        // ignore
      }
      throw new Error(msg);
    }
    const blob = await resp.blob();
    const ext = payload.format;
    const parsedName = parseContentDispositionFilename(resp.headers.get("Content-Disposition"));
    const safe =
      (payload.title || "工作台文档").replace(/[\\/:*?"<>|\s]+/g, "-").slice(0, 60) || "studio-artifact";
    return { blob, filename: parsedName || `${safe}.${ext}` };
  },
  importVaultUrls: (payload: {
    vault_id: string;
    urls: string[];
    folder?: string;
    overwrite?: boolean;
  }) => requestJson<ImportUrlResponse>("/api/vaults/import-url", payload),
  importVaultContent: (payload: {
    vault_id: string;
    content: string;
    source_url?: string;
    title?: string;
    content_format?: "auto" | "html" | "markdown";
    folder?: string;
    overwrite?: boolean;
  }) => requestJson<ImportContentResponse>("/api/vaults/import-content", payload),

  // Tencent ima Read-Only Integration
  getImaStatus: () => requestJson<ImaStatusResponse>("/api/integrations/ima/status"),
  saveImaCredentials: (payload: { client_id: string; api_key: string; verify?: boolean }) =>
    requestJson<ImaStatusResponse>("/api/integrations/ima/credentials", payload),
  clearImaCredentials: () =>
    requestJson<ImaStatusResponse>("/api/integrations/ima/credentials", { clear: true }),
  listImaKbs: () => requestJson<{ kbs: ImaKbItem[] }>("/api/integrations/ima/kbs"),
  connectImaKb: (payload: { kb_id: string; kb_name?: string; vault_id?: string; sync_now?: boolean; async?: boolean }) =>
    requestJson<{
      ok: boolean;
      created: boolean;
      vault_id: string;
      name: string;
      ima_kb_id: string;
      job?: AsyncJobRecord | null;
    }>("/api/integrations/ima/connect", payload),
  syncImaVault: (vault_id: string, force = false) =>
    requestJson<AsyncJobRecord>("/api/integrations/ima/sync", { vault_id, force }),
  disconnectIma: (payload: { vault_id?: string; clear_credentials?: boolean }) =>
    requestJson<{ ok: boolean; removed_vault: boolean; status: ImaStatusResponse }>(
      "/api/integrations/ima/disconnect",
      payload,
    ),

  // NAS (Synology DSM / WebDAV) Read-Only Multi-Connection Integration
  getNasStatus: () => requestJson<NasStatusResponse>("/api/integrations/nas/status"),
  saveNasConnection: (payload: {
    connection_id?: string;
    name?: string;
    base_url: string;
    protocol?: "auto" | "synology" | "webdav";
    username?: string;
    password?: string;
    insecure_tls?: boolean;
    verify?: boolean;
  }) =>
    requestJson<{ ok: boolean; connection_id: string; protocol: string; status: NasStatusResponse }>(
      "/api/integrations/nas/connections",
      payload,
    ),
  deleteNasConnection: (delete_id: string) =>
    requestJson<{ ok: boolean; status: NasStatusResponse }>("/api/integrations/nas/connections", {
      delete_id,
    }),
  browseNas: (payload: { connection_id: string; remote_path?: string }) =>
    requestJson<{ connection_id: string; protocol: string; path: string; entries: NasBrowseEntry[] }>(
      "/api/integrations/nas/browse",
      payload,
    ),
  connectNasFolder: (payload: {
    connection_id: string;
    remote_path: string;
    vault_name?: string;
    vault_id?: string;
    sync_now?: boolean;
    async?: boolean;
  }) =>
    requestJson<{
      ok: boolean;
      created: boolean;
      vault_id: string;
      name: string;
      connection_id: string;
      remote_path: string;
      job?: AsyncJobRecord | null;
    }>("/api/integrations/nas/connect", payload),
  syncNasVault: (vault_id: string, force = false) =>
    requestJson<AsyncJobRecord>("/api/integrations/nas/sync", { vault_id, force }),
  disconnectNasVault: (vault_id: string) =>
    requestJson<{ ok: boolean; vault_id: string; status: NasStatusResponse }>(
      "/api/integrations/nas/disconnect",
      { vault_id },
    ),

  // SVN (HTTP/HTTPS mod_dav_svn) Read-Only Multi-Connection Integration
  getSvnStatus: () => requestJson<SvnStatusResponse>("/api/integrations/svn/status"),
  saveSvnConnection: (payload: {
    connection_id?: string;
    name?: string;
    repo_url: string;
    username?: string;
    password?: string;
    insecure_tls?: boolean;
    verify?: boolean;
  }) =>
    requestJson<{ ok: boolean; connection_id: string; revision: string; status: SvnStatusResponse }>(
      "/api/integrations/svn/connections",
      payload,
    ),
  deleteSvnConnection: (delete_id: string) =>
    requestJson<{ ok: boolean; status: SvnStatusResponse }>("/api/integrations/svn/connections", {
      delete_id,
    }),
  browseSvn: (payload: { connection_id: string; remote_path?: string }) =>
    requestJson<{ connection_id: string; path: string; revision: string; entries: SvnBrowseEntry[] }>(
      "/api/integrations/svn/browse",
      payload,
    ),
  connectSvnPath: (payload: {
    connection_id: string;
    remote_path?: string;
    vault_name?: string;
    vault_id?: string;
    sync_now?: boolean;
    async?: boolean;
  }) =>
    requestJson<{
      ok: boolean;
      created: boolean;
      vault_id: string;
      name: string;
      connection_id: string;
      remote_path: string;
      job?: AsyncJobRecord | null;
    }>("/api/integrations/svn/connect", payload),
  syncSvnVault: (vault_id: string, force = false) =>
    requestJson<AsyncJobRecord>("/api/integrations/svn/sync", { vault_id, force }),
  disconnectSvnVault: (vault_id: string) =>
    requestJson<{ ok: boolean; vault_id: string; status: SvnStatusResponse }>(
      "/api/integrations/svn/disconnect",
      { vault_id },
    ),

  // Feishu / Lark Read-Only Multi-App Integration
  getFeishuStatus: () => requestJson<FeishuStatusResponse>("/api/integrations/feishu/status"),
  saveFeishuConnection: (payload: {
    connection_id?: string;
    name?: string;
    domain?: "feishu" | "lark";
    app_id?: string;
    app_secret?: string;
    verify?: boolean;
  }) =>
    requestJson<{ ok: boolean; connection_id: string; warning?: string; status: FeishuStatusResponse }>(
      "/api/integrations/feishu/connections",
      payload,
    ),
  deleteFeishuConnection: (delete_id: string) =>
    requestJson<{ ok: boolean; status: FeishuStatusResponse }>(
      "/api/integrations/feishu/connections",
      { delete_id },
    ),
  clearFeishuUserAuth: (clear_user_auth_id: string) =>
    requestJson<{ ok: boolean; status: FeishuStatusResponse }>(
      "/api/integrations/feishu/connections",
      { clear_user_auth_id },
    ),
  startFeishuOAuth: (payload: { connection_id: string; redirect_uri?: string }) =>
    requestJson<{ ok: boolean; authorize_url: string; state: string; redirect_uri: string }>(
      "/api/integrations/feishu/oauth/start",
      payload,
    ),
  startFeishuQrLogin: (payload?: { domain?: "feishu" | "lark"; connection_id?: string }) =>
    requestJson<FeishuQrLoginStatusResponse>("/api/integrations/feishu/qr/start", payload || {}),
  getFeishuQrLoginStatus: (session_id: string) =>
    requestJson<FeishuQrLoginStatusResponse>(
      `/api/integrations/feishu/qr/status?session_id=${encodeURIComponent(session_id)}`,
    ),
  cancelFeishuQrLogin: (session_id = "") =>
    requestJson<{ ok: boolean; cancelled: number }>("/api/integrations/feishu/qr/cancel", {
      session_id,
    }),
  listFeishuSpaces: (connection_id: string) =>
    requestJson<{ connection_id: string; spaces: FeishuSpaceItem[] }>(
      "/api/integrations/feishu/spaces",
      { connection_id },
    ),
  browseFeishuNodes: (payload: {
    connection_id: string;
    space_id: string;
    parent_node_token?: string;
  }) =>
    requestJson<{
      connection_id: string;
      space_id: string;
      parent_node_token: string;
      nodes: FeishuNodeItem[];
    }>("/api/integrations/feishu/browse", payload),
  resolveFeishuUrl: (payload: { connection_id: string; url_or_token: string }) =>
    requestJson<{ connection_id: string; node: FeishuNodeItem }>(
      "/api/integrations/feishu/resolve",
      payload,
    ),
  connectFeishuSpace: (payload: {
    connection_id: string;
    space_id: string;
    node_token?: string;
    vault_name?: string;
    vault_id?: string;
    sync_now?: boolean;
    async?: boolean;
  }) =>
    requestJson<{
      ok: boolean;
      created: boolean;
      vault_id: string;
      name: string;
      connection_id: string;
      space_id: string;
      node_token: string;
      job?: AsyncJobRecord | null;
    }>("/api/integrations/feishu/connect", payload),
  syncFeishuVault: (vault_id: string, force = false) =>
    requestJson<AsyncJobRecord>("/api/integrations/feishu/sync", { vault_id, force }),
  disconnectFeishuVault: (vault_id: string) =>
    requestJson<{ ok: boolean; vault_id: string; status: FeishuStatusResponse }>(
      "/api/integrations/feishu/disconnect",
      { vault_id },
    ),

  // DingTalk (dws-cli) Read-Only Integration
  getDingTalkStatus: () => requestJson<DingTalkStatusResponse>("/api/integrations/dingtalk/status"),
  installDingTalkCli: (force = false) =>
    requestJson<{ ok: boolean; bin_version: string; bin_path: string; sha256_verified: boolean }>(
      "/api/integrations/dingtalk/install",
      { force },
    ),
  startDingTalkLogin: (payload?: { mode?: "device" | "loopback"; intl?: boolean; lang?: "zh" | "en" }) =>
    requestJson<DingTalkLoginStatusResponse>("/api/integrations/dingtalk/login/start", payload || {}),
  getDingTalkLoginStatus: (session_id: string) =>
    requestJson<DingTalkLoginStatusResponse>(
      `/api/integrations/dingtalk/login/status?session_id=${encodeURIComponent(session_id)}`,
    ),
  cancelDingTalkLogin: (session_id: string) =>
    requestJson<{ ok: boolean; state: string }>("/api/integrations/dingtalk/login/cancel", { session_id }),
  setDingTalkProfile: (profile: string) =>
    requestJson<{ ok: boolean; active_profile: string; corp_name: string; user_name: string }>(
      "/api/integrations/dingtalk/profile",
      { profile },
    ),
  logoutDingTalk: (payload?: { profile?: string; all?: boolean }) =>
    requestJson<{ ok: boolean; status: DingTalkStatusResponse }>("/api/integrations/dingtalk/logout", payload || {}),
  listDingTalkWikis: (scope: "org" | "my" | "all" = "all") =>
    requestJson<{ spaces: DingTalkWikiSpace[]; complete: boolean; connected_map: Record<string, string> }>(
      `/api/integrations/dingtalk/wikis?scope=${encodeURIComponent(scope)}`,
    ),
  listDingTalkGroups: () =>
    requestJson<DingTalkGroupsResponse>("/api/integrations/dingtalk/groups"),
  previewDingTalkMinutes: (params: { scope?: "mine" | "shared" | "all"; days?: number; tag_id?: string }) => {
    const qs = new URLSearchParams();
    if (params.scope) qs.set("scope", params.scope);
    if (params.days !== undefined) qs.set("days", String(params.days));
    if (params.tag_id) qs.set("tag_id", params.tag_id);
    return requestJson<DingTalkMinutesPreviewResponse>(
      `/api/integrations/dingtalk/minutes/preview?${qs.toString()}`,
    );
  },
  connectDingTalkSource: (payload: DingTalkConnectPayload) =>
    requestJson<{
      ok: boolean;
      created: boolean;
      vault_id: string;
      source_type: string;
      target_id: string;
      name: string;
      job?: AsyncJobRecord | null;
    }>("/api/integrations/dingtalk/connect", payload),
  setDingTalkVaultPrivacy: (payload: DingTalkPrivacyPayload) =>
    requestJson<DingTalkPrivacyResponse>("/api/integrations/dingtalk/privacy", payload),
  syncDingTalkVault: (vault_id: string, force = false) =>
    requestJson<AsyncJobRecord>("/api/integrations/dingtalk/sync", { vault_id, force }),
  setDingTalkSchedule: (interval: DingTalkSyncInterval) =>
    requestJson<{ ok: boolean; status: DingTalkStatusResponse }>(
      "/api/integrations/dingtalk/schedule",
      { interval },
    ),
  updateDingTalkChatLookback: (payload: { vault_id: string; days: number; resync?: boolean }) =>
    requestJson<{
      ok: boolean;
      vault_id: string;
      days: number;
      job?: AsyncJobRecord | null;
      status: DingTalkStatusResponse;
    }>("/api/integrations/dingtalk/chat-lookback", payload),
  syncAllDingTalkVaults: (force = false) =>
    requestJson<{
      ok: boolean;
      already_running: boolean;
      vault_count: number;
      status: DingTalkStatusResponse;
    }>("/api/integrations/dingtalk/sync-all", { force }),
  disconnectDingTalk: (payload: { vault_id?: string; logout?: boolean }) =>
    requestJson<{ ok: boolean; removed_vault: boolean; status: DingTalkStatusResponse }>(
      "/api/integrations/dingtalk/disconnect",
      payload,
    ),

  // Logs & Telemetry
  logsList: (params: {
    limit?: number;
    before_id?: number;
    client?: string;
    vault_id?: string;
    only_missing?: boolean;
    only_errors?: boolean;
    min_elapsed_ms?: number;
    q?: string;
  }) => {
    const qs = new URLSearchParams();
    if (params.limit) qs.set("limit", String(params.limit));
    if (params.before_id) qs.set("before_id", String(params.before_id));
    if (params.client) qs.set("client", params.client);
    if (params.vault_id) qs.set("vault_id", params.vault_id);
    if (params.only_missing) qs.set("only_missing", "1");
    if (params.only_errors) qs.set("only_errors", "1");
    if (params.min_elapsed_ms) qs.set("min_elapsed_ms", String(params.min_elapsed_ms));
    if (params.q) qs.set("q", params.q);
    return requestJson<{ items: LogInvocation[]; latest_id: number; next_before_id: number | null }>(
      `/api/logs/list?${qs.toString()}`,
    );
  },
  logsStats: (hours = 24) => requestJson<LogStatsResponse>(`/api/logs/stats?hours=${hours}`),
  logsClear: () => requestJson<{ cleared: number }>("/api/logs/clear", {}),

  // Network & OTP Pairing
  networkDiscover: (refresh = false) =>
    requestJson<NetworkDiscoveryResponse>(`/api/network/discover?refresh=${refresh ? "1" : "0"}`),
  createPairingCode: (payload: {
    token_id?: string;
    allowed_vaults?: string[];
    groups?: string[];
    llm_egress_policy?: LlmEgressPolicy;
    ttl_sec?: number;
    urls?: string[];
  }) =>
    requestJson<{
      code: string;
      otp_id: string;
      expires_at: number;
      ttl_sec: number;
      urls: string[];
      instance_id: string;
      fp: string;
      token_id?: string;
      token_label?: string;
      allowed_vaults?: string[];
    }>("/api/network/pairing-code", payload),
  connectWithPairingCode: (payload: { code: string; client_label?: string; sync_clients?: boolean }) =>
    requestJson<{
      paired_host: string;
      latency_ms: number;
      connected_vaults: { id: string; remote_vault_id: string; name: string }[];
    }>("/api/network/connect-code", payload),
  lanGatewayStart: (port = 8090) => requestJson<unknown>("/api/lan-gateway/start", { host: "0.0.0.0", port }),
  lanGatewayStop: () => requestJson<unknown>("/api/lan-gateway/stop", {}),
  probeRemote: (gateway_url: string, token: string) =>
    requestJson<{
      gateway_url: string;
      uid: string;
      groups: string[];
      vaults: { remote_vault_id: string; name: string; docs: number; sections: number }[];
    }>("/api/remotes/probe", { gateway_url, token }),
  connectRemote: (payload: {
    gateway_url: string;
    token: string;
    remote_vault_ids?: string[];
    sync_clients?: boolean;
  }) => requestJson<unknown>("/api/remotes/connect", payload),
  updateRemote: (payload: {
    vault_id: string;
    gateway_url?: string;
    token?: string;
    sync_clients?: boolean;
  }) =>
    requestJson<{
      vault_id: string;
      gateway_url: string;
      uid: string;
      groups: string[];
      docs: number;
      sections: number;
      token_masked: string;
      client_sync: { client_id: string; client_name: string }[];
    }>("/api/remotes/update", payload),
  testRemote: (vault_id: string) =>
    requestJson<{
      ok: boolean;
      vault_id: string;
      gateway_url: string;
      uid?: string;
      groups?: string[];
      docs?: number;
      sections?: number;
      latency_ms: number;
      error: string;
    }>("/api/remotes/test", { vault_id }),
  disconnectRemote: (payload: { vault_id: string; sync_clients?: boolean }) =>
    requestJson<{
      vault_id: string;
      disconnected: boolean;
      disconnected_at?: string;
      client_sync?: { client_id: string; client_name: string }[];
    }>("/api/remotes/disconnect", payload),
  reconnectRemote: (payload: { vault_id: string; sync_clients?: boolean }) =>
    requestJson<{
      vault_id: string;
      gateway_url: string;
      uid: string;
      groups: string[];
      docs: number;
      sections: number;
      disconnected: boolean;
      client_sync?: { client_id: string; client_name: string }[];
    }>("/api/remotes/reconnect", payload),
  batchDisconnectRemotes: async (payload: { vault_ids: string[]; sync_clients?: boolean }) => {
    try {
      return await requestJson<{
        disconnected_ids: string[];
        count: number;
        disconnected_at?: string;
        client_sync?: { client_id: string; client_name: string }[];
      }>("/api/remotes/batch-disconnect", payload);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      if (!/404|not found/i.test(msg)) throw err;
      const done: string[] = [];
      const syncFlag = payload.sync_clients ?? true;
      for (let i = 0; i < payload.vault_ids.length; i += 1) {
        const vid = payload.vault_ids[i];
        await api.disconnectRemote({ vault_id: vid, sync_clients: syncFlag && i === payload.vault_ids.length - 1 });
        done.push(vid);
      }
      return { disconnected_ids: done, count: done.length };
    }
  },
  batchReconnectRemotes: async (payload: { vault_ids: string[]; sync_clients?: boolean }) => {
    try {
      return await requestJson<{
        reconnected_ids: string[];
        failed: { vault_id: string; error: string }[];
        count: number;
        client_sync?: { client_id: string; client_name: string }[];
      }>("/api/remotes/batch-reconnect", payload);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      if (!/404|not found/i.test(msg)) throw err;
      const done: string[] = [];
      const failed: { vault_id: string; error: string }[] = [];
      const syncFlag = payload.sync_clients ?? true;
      for (let i = 0; i < payload.vault_ids.length; i += 1) {
        const vid = payload.vault_ids[i];
        try {
          await api.reconnectRemote({ vault_id: vid, sync_clients: syncFlag && i === payload.vault_ids.length - 1 });
          done.push(vid);
        } catch (e) {
          failed.push({ vault_id: vid, error: e instanceof Error ? e.message : String(e) });
        }
      }
      return { reconnected_ids: done, failed, count: done.length };
    }
  },

  // Tokens & ACL
  createToken: (payload: {
    uid: string;
    label?: string;
    groups: string[];
    allowed_vaults: string[];
    expires_at?: string;
    llm_egress_policy?: LlmEgressPolicy;
  }) => requestJson<{ token: string; record: TokenRecord }>("/api/tokens/create", payload),
  updateToken: (payload: {
    id: string;
    label?: string;
    groups?: string[];
    allowed_vaults?: string[];
    disabled?: boolean;
    expires_at?: string;
    llm_egress_policy?: LlmEgressPolicy;
  }) => requestJson<{ updated: boolean }>("/api/tokens/update", payload),
  revealToken: (id: string) => requestJson<{ id: string; token: string }>("/api/tokens/reveal", { id }),
  rotateToken: (id: string) => requestJson<{ token: string; record: TokenRecord }>("/api/tokens/rotate", { id }),
  deleteToken: (id: string) => requestJson<{ deleted: boolean }>("/api/tokens/delete", { id }),
  getIpAccess: () => requestJson<IpAccessResponse>("/api/network/ip-access"),
  saveIpPolicy: (payload: {
    mode?: "blocklist" | "allowlist";
    allowed_ips?: string[];
    blocked_ips?: string[];
  }) => requestJson<{ policy: IpAccessPolicy }>("/api/network/ip-access/policy", payload),
  applyIpAction: (payload: { ip: string; action: "allow" | "block" | "remove_rule" | "clear_record" }) =>
    requestJson<{ policy: IpAccessPolicy; deleted?: boolean }>("/api/network/ip-access/action", payload),
  saveAcl: (acl: Record<string, { allow: string[]; deny: string[] }>) =>
    requestJson<{ acl: Record<string, { allow: string[]; deny: string[] }> }>("/api/acl/save", { acl }),
  saveGroupVaults: (group_vaults: GroupVaultMap) =>
    requestJson<{ group_vaults: GroupVaultMap; updated_tokens: number }>("/api/group-vaults/save", { group_vaults }),
  simulateAcl: (token_id: string, vault_id: string) =>
    requestJson<{
      vault_allowed: boolean;
      reason: string;
      allowed_sources_count?: number;
      denied_sources_count?: number;
      allowed_sources: string[];
      denied_sources: string[];
      allowed_wiki: string[];
      denied_wiki: string[];
    }>("/api/acl/simulate", { token_id, vault_id }),

  // Clients
  scanClients: () =>
    requestJson<{
      clients: OverviewResponse["clients"];
      installed_count: number;
      synced_count: number;
      total_supported: number;
    }>("/api/clients/scan"),
  previewClient: (payload: {
    client_id: string;
    mode: string;
    vault_ids: string[];
    gateway_url?: string;
    token?: string;
    include_memory?: boolean;
    topology?: ClientMcpTopology;
    remove_unlisted_wctx?: boolean;
  }) =>
    requestJson<{
      client_id: string;
      config_path: string;
      snippet: string;
      topology?: ClientMcpTopology;
      will_add?: string[];
      will_keep?: string[];
      will_remove?: string[];
    }>("/api/clients/preview", payload),
  syncClients: (payload: {
    client_ids: string[];
    mode: string;
    vault_ids: string[];
    gateway_url?: string;
    token?: string;
    remove_unlisted_wctx?: boolean;
    include_memory?: boolean;
    topology?: ClientMcpTopology;
  }) => requestJson<{ results: { client_id: string; client_name: string; path: string; written: string[] }[] }>(
    "/api/clients/sync",
    payload,
  ),
  disconnectClients: (client_ids: string[]) =>
    requestJson<{ results: { client_id: string; client_name: string; path: string; removed: string[] }[] }>(
      "/api/clients/disconnect",
      { client_ids },
    ),
  reloadStaleClients: () =>
    requestJson<{
      reloaded: string[];
      results: { client_id: string; client_name: string; path: string; written: string[] }[];
      mcp_engine_status: McpEngineStatus;
    }>("/api/clients/reload-stale", {}),

  // Memory
  listMemory: (
    vault_id: string,
    status = "all",
    kind = "all",
    q = "",
    scope = "all",
    sort = "default",
    temporal?: MemoryListTemporalParams,
  ) =>
    requestJson<{
      vault_id?: string;
      vault_name?: string;
      count?: number;
      counts?: Record<string, number>;
      items?: MemoryItem[];
      notes?: MemoryItem[];
    }>(
      `/api/memory/list?${buildMemoryListQuery({
        vault_id,
        status,
        kind,
        scope,
        q,
        sort,
        temporal,
      })}`,
    ),
  createMemory: (payload: {
    vault_id: string;
    text: string;
    kind: string;
    scope?: string;
    project?: string;
    related_sources?: string[];
    tags?: string[];
    triggers?: string[];
    entities?: string[];
    why?: string;
    pinned?: boolean;
    expires_at?: string;
    occurred_start?: string;
    occurred_end?: string;
    supersedes?: string;
    auto_supersede?: boolean;
  }) =>
    requestJson<
      MemoryItem & {
        action?: string;
        auto_superseded_id?: string;
        auto_supersede_reason?: string;
        conflict_ids?: string[];
        blocked_reasons?: Record<string, string>;
      }
    >("/api/memory/create", payload),
  updateMemory: (payload: {
    vault_id: string;
    note_id: string;
    text?: string;
    kind?: string;
    status?: string;
    scope?: string;
    project?: string;
    related_sources?: string[];
    tags?: string[];
    triggers?: string[];
    entities?: string[];
    why?: string;
    pinned?: boolean;
    expires_at?: string;
    occurred_start?: string;
    occurred_end?: string;
  }) => requestJson<MemoryItem>("/api/memory/update", payload),
  deleteMemory: (vault_id: string, note_id: string) =>
    requestJson<{ deleted: boolean }>("/api/memory/delete", { vault_id, note_id }),
  importMemory: (vault_id: string, items: unknown[]) =>
    requestJson<{ imported_count: number }>("/api/memory/import", { vault_id, items }),
  getMemoryCore: () => requestJson<MemoryCoreInfo>("/api/memory/core"),
  getMemoryPortrait: () => requestJson<MemoryPortraitInfo>("/api/memory/portrait"),
  generateMemoryPortrait: (payload?: {
    force?: boolean;
    dry_run?: boolean;
    no_llm?: boolean;
  }) => requestJson<MemoryPortraitReport>("/api/memory/portrait", payload || {}),
  saveMemorySettings: (memory_mcp_enabled: boolean, sync_clients = false) =>
    requestJson<{ memory_mcp_enabled: boolean; sync_results?: unknown[] }>("/api/memory/settings", {
      memory_mcp_enabled,
      sync_clients,
    }),
  lintMemory: (vault_id: string, apply_expire = true) =>
    requestJson<MemoryLintReport>("/api/memory/lint", { vault_id, apply_expire }),
  dreamMemory: (vault_id: string, dry_run = false) =>
    requestJson<MemoryDreamReport>("/api/memory/dream", { vault_id, dry_run }),
  autofillMemory: (payload: {
    vault_id: string;
    text: string;
    scope?: string;
    project?: string;
    existing_kind?: string;
  }) => requestJson<MemoryAutofillResult>("/api/memory/autofill", payload),
  enrichMemory: (payload: {
    vault_id: string;
    note_id: string;
    auto_kind?: boolean;
    auto_pinned?: boolean;
    overwrite_existing?: boolean;
  }) => requestJson<MemoryItem & { ai_draft?: MemoryAutofillResult }>("/api/memory/enrich", payload),
  listMemoryProjects: (dormant_days = 90) =>
    requestJson<{ count: number; projects: MemoryProjectInfo[] }>(
      `/api/memory/projects?dormant_days=${dormant_days}`,
    ),
  setMemoryProjectStatus: (project: string, status: "active" | "dormant" | "archived", reason = "") =>
    requestJson<MemoryProjectInfo>("/api/memory/project-status", { project, status, reason }),
  listMemoryConflicts: (vault_id = "__global__", status = "open", project = "") =>
    requestJson<{ vault_id: string; count: number; conflicts: MemoryConflictRecord[] }>(
      `/api/memory/conflicts?vault_id=${encodeURIComponent(vault_id)}&status=${encodeURIComponent(status)}&project=${encodeURIComponent(project)}`,
    ),
  resolveMemoryConflict: (
    vault_id: string,
    conflict_id: string,
    decision: "replace" | "coexist" | "discard_new",
    reason = "",
  ) =>
    requestJson<{ resolved: boolean; conflict_id: string; decision: string }>(
      "/api/memory/conflict-resolve",
      { vault_id, conflict_id, decision, reason },
    ),
  changeAdminPassword: (payload: {
    current_password: string;
    new_password: string;
    confirm_password: string;
  }) =>
    requestJson<{ ok: boolean; username: string }>("/api/auth/change-password", payload),
  logoutAdmin: async () => {
    try {
      await fetch("/auth/logout", {
        method: "POST",
        credentials: "same-origin",
        headers: { Accept: "application/json" },
      });
    } finally {
      if (typeof window !== "undefined") {
        window.location.assign("/");
      }
    }
  },
};

/**
 * Subscribe to `/api/logs/stream` using `fetch()` ReadableStream so custom
 * `X-WCTX-Admin-Token` / `X-WCTX-CSRF` headers are sent without URL query leaks.
 */
export function subscribeLogStream(handlers: {
  onInit: (items: LogInvocation[]) => void;
  onLog: (item: LogInvocation) => void;
  onStatus?: (connected: boolean) => void;
}): () => void {
  let aborted = false;
  let controller: AbortController | null = null;
  let lastId = 0;
  let backoffMs = 800;

  async function pump() {
    while (!aborted) {
      controller = new AbortController();
      try {
        const resp = await authFetch(
          `/api/logs/stream?after_id=${lastId}`,
          { signal: controller.signal },
          lastId > 0 ? { "Last-Event-ID": String(lastId) } : undefined,
        );
        if (!resp.ok || !resp.body) {
          throw new Error(`SSE HTTP ${resp.status}`);
        }
        handlers.onStatus?.(true);
        backoffMs = 800;

        const reader = resp.body.getReader();
        const decoder = new TextDecoder("utf-8");
        let buffer = "";
        let curEvent = "message";
        let curData: string[] = [];
        let curId = "";

        const dispatch = () => {
          if (curData.length === 0) {
            curEvent = "message";
            curId = "";
            return;
          }
          const raw = curData.join("\n");
          if (curId && /^\d+$/.test(curId)) {
            lastId = Math.max(lastId, Number(curId));
          }
          try {
            const parsed = JSON.parse(raw);
            if (curEvent === "init" && Array.isArray(parsed?.items)) {
              for (const it of parsed.items as LogInvocation[]) {
                lastId = Math.max(lastId, it.id);
              }
              handlers.onInit(parsed.items as LogInvocation[]);
            } else if (curEvent === "log" && parsed && typeof parsed === "object") {
              const row = parsed as LogInvocation;
              lastId = Math.max(lastId, row.id);
              handlers.onLog(row);
            }
          } catch {
            // ignore keepalive/malformed chunk
          }
          curEvent = "message";
          curData = [];
          curId = "";
        };

        while (!aborted) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split(/\r?\n/);
          buffer = lines.pop() || "";
          for (const ln of lines) {
            if (ln === "") {
              dispatch();
            } else if (ln.startsWith(":")) {
              // keepalive comment
            } else if (ln.startsWith("event:")) {
              curEvent = ln.slice(6).trim();
            } else if (ln.startsWith("id:")) {
              curId = ln.slice(3).trim();
            } else if (ln.startsWith("data:")) {
              curData.push(ln.slice(5).trimStart());
            }
          }
        }
      } catch {
        handlers.onStatus?.(false);
      }
      if (aborted) break;
      await new Promise((r) => setTimeout(r, backoffMs));
      backoffMs = Math.min(8000, backoffMs * 1.6);
    }
  }

  void pump();
  return () => {
    aborted = true;
    controller?.abort();
  };
}

/**
 * Pure SSE line parser + fetch streamer for POST /api/assistant/ask.
 * Flushes remaining decoder and buffer bytes when stream reaches EOF.
 */
export async function streamAssistantAsk(
  payload: {
    vault_id: string;
    question: string;
    principal_spec?: { type: "admin" | "group" | "token"; groups?: string[]; token_id?: string };
    history?: { q: string; a: string }[];
  },
  handlers: {
    onEvidence: (resp: Record<string, unknown> & { citations?: AssistantCitation[] }) => void;
    onThinking: (thinking: boolean) => void;
    onDelta: (text: string) => void;
    onDone: (meta: AssistantDoneMeta) => void;
    onError: (message: string) => void;
  },
  signal: AbortSignal,
): Promise<void> {
  const resp = await authFetch(
    "/api/assistant/ask",
    {
      method: "POST",
      body: JSON.stringify(payload),
      signal,
    },
    { "Content-Type": "application/json" },
  );

  if (!resp.ok || !resp.body) {
    const text = await resp.text().catch(() => "");
    let errMsg = `HTTP ${resp.status}`;
    try {
      const parsed = JSON.parse(text) as { error?: string };
      if (parsed?.error) errMsg = parsed.error;
    } catch {
      if (text) errMsg = text;
    }
    throw new Error(errMsg);
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let curEvent = "message";
  let curData: string[] = [];

  const dispatch = () => {
    if (curData.length === 0) {
      curEvent = "message";
      return;
    }
    const raw = curData.join("\n");
    curData = [];
    const ev = curEvent;
    curEvent = "message";
    try {
      const parsed = JSON.parse(raw) as Record<string, unknown>;
      if (ev === "evidence") {
        handlers.onEvidence(parsed as Record<string, unknown> & { citations?: AssistantCitation[] });
      } else if (ev === "thinking") {
        handlers.onThinking(Boolean(parsed?.thinking));
      } else if (ev === "delta") {
        handlers.onDelta(String(parsed?.text || ""));
      } else if (ev === "done") {
        handlers.onDone(parsed as unknown as AssistantDoneMeta);
      } else if (ev === "error") {
        handlers.onError(String(parsed?.error || "生成失败"));
      }
    } catch {
      if (ev === "error") handlers.onError(raw);
    }
  };

  const feedLines = (lines: string[]) => {
    for (const ln of lines) {
      if (ln === "") {
        dispatch();
      } else if (ln.startsWith(":")) {
        // keepalive comment
      } else if (ln.startsWith("event:")) {
        curEvent = ln.slice(6).trim();
      } else if (ln.startsWith("data:")) {
        curData.push(ln.slice(5).trimStart());
      }
    }
  };

  while (true) {
    const { value, done } = await reader.read();
    if (done) {
      buffer += decoder.decode();
      if (buffer) {
        feedLines(buffer.split(/\r?\n/));
        buffer = "";
      }
      dispatch();
      break;
    }
    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split(/\r?\n/);
    buffer = lines.pop() || "";
    feedLines(lines);
  }
}

export async function streamAgentAsk(
  payload: {
    vault_ids: string[];
    question: string;
    mode?: "fast" | "deep_research";
    research_plan?: ResearchPlan;
    conv_id?: string;
    workbench_active?: boolean;
    ephemeral_ws_id?: string;
    explicit_visual_focus?: boolean;
    use_dingtalk_live?: boolean;
    history?: { q: string; a: string; status?: string; error?: string; citations?: AgentCitation[] }[];
  },
  handlers: {
    onMeta?: (meta: {
      conv_id: string;
      turn_id: string;
      incognito: boolean;
      ephemeral_ws_id?: string;
      workspace_id?: string;
      vault_ids: string[];
      excluded_vaults: { id: string; name: string; error: string }[];
      mode?: "fast" | "deep_research";
    }) => void;
    onTool?: (step: AgentToolStep) => void;
    onEvidence?: (resp: { citations?: AgentCitation[] }) => void;
    onArtifact?: (artifact: AgentArtifactEvent) => void;
    onDiffHunk?: (payload: WorkspaceDiffHunk | { hunk?: WorkspaceDiffHunk; hunks?: WorkspaceDiffHunk[] }) => void;
    onThinking?: (thinking: boolean) => void;
    onDelta?: (text: string) => void;
    onResetDelta?: () => void;
    onDone?: (
      meta: AssistantDoneMeta & {
        retrieval_mode?: string;
        degraded_reason?: string;
        rounds?: number;
        tool_calls?: number;
        conv_id?: string;
        turn_id?: string;
        incognito?: boolean;
        ephemeral_ws_id?: string;
        workspace_id?: string;
        workspace_rev?: number;
        visual_candidates?: VisualCandidate[];
        artifact?: AgentArtifactEvent;
        excluded_vaults?: { id: string; name: string; error: string }[];
        evidence_truncated?: boolean;
        evidence_kept_count?: number;
        research_plan?: {
          title?: string;
          outline?: string[];
          sub_questions?: string[];
        };
      },
    ) => void;
    onError?: (errObj: { code?: string; error: string }) => void;
  },
  signal: AbortSignal,
): Promise<void> {
  const resp = await authFetch(
    "/api/assistant/agent-ask",
    {
      method: "POST",
      body: JSON.stringify(payload),
      signal,
    },
    { "Content-Type": "application/json" },
  );

  if (!resp.ok || !resp.body) {
    const text = await resp.text().catch(() => "");
    let errMsg = `HTTP ${resp.status}`;
    try {
      const parsed = JSON.parse(text) as { error?: string };
      if (parsed?.error) errMsg = parsed.error;
    } catch {
      if (text) errMsg = text;
    }
    const err = new Error(errMsg) as Error & { status?: number };
    err.status = resp.status;
    throw err;
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let curEvent = "message";
  let curData: string[] = [];

  const dispatch = () => {
    if (curData.length === 0) {
      curEvent = "message";
      return;
    }
    const raw = curData.join("\n");
    curData = [];
    const ev = curEvent;
    curEvent = "message";
    try {
      const parsed = JSON.parse(raw) as Record<string, unknown>;
      if (ev === "meta") {
        handlers.onMeta?.(
          parsed as {
            conv_id: string;
            turn_id: string;
            incognito: boolean;
            ephemeral_ws_id?: string;
            workspace_id?: string;
            vault_ids: string[];
            excluded_vaults: { id: string; name: string; error: string }[];
          },
        );
      } else if (ev === "tool") {
        handlers.onTool?.(parsed as unknown as AgentToolStep);
      } else if (ev === "evidence") {
        handlers.onEvidence?.(parsed as { citations?: AgentCitation[] });
      } else if (ev === "artifact") {
        handlers.onArtifact?.(parsed as unknown as AgentArtifactEvent);
      } else if (ev === "diff_hunk") {
        handlers.onDiffHunk?.(
          parsed as unknown as WorkspaceDiffHunk | { hunk?: WorkspaceDiffHunk; hunks?: WorkspaceDiffHunk[] },
        );
      } else if (ev === "thinking") {
        handlers.onThinking?.(Boolean(parsed?.thinking));
      } else if (ev === "delta") {
        handlers.onDelta?.(String(parsed?.text || ""));
      } else if (ev === "reset_delta") {
        handlers.onResetDelta?.();
      } else if (ev === "done") {
        handlers.onDone?.(
          parsed as unknown as AssistantDoneMeta & {
            retrieval_mode?: string;
            degraded_reason?: string;
            rounds?: number;
            tool_calls?: number;
            conv_id?: string;
            turn_id?: string;
            incognito?: boolean;
            ephemeral_ws_id?: string;
            workspace_id?: string;
            workspace_rev?: number;
            visual_candidates?: VisualCandidate[];
            artifact?: AgentArtifactEvent;
            excluded_vaults?: { id: string; name: string; error: string }[];
          },
        );
      } else if (ev === "error") {
        handlers.onError?.({
          code: typeof parsed?.code === "string" ? parsed.code : undefined,
          error: String(parsed?.error || "生成失败"),
        });
      }
    } catch {
      if (ev === "error") handlers.onError?.({ error: raw });
    }
  };

  const feedLines = (lines: string[]) => {
    for (const ln of lines) {
      if (ln === "") {
        dispatch();
      } else if (ln.startsWith(":")) {
        // keepalive comment
      } else if (ln.startsWith("event:")) {
        curEvent = ln.slice(6).trim();
      } else if (ln.startsWith("data:")) {
        curData.push(ln.slice(5).trimStart());
      }
    }
  };

  while (true) {
    const { value, done } = await reader.read();
    if (done) {
      buffer += decoder.decode();
      if (buffer) {
        feedLines(buffer.split(/\r?\n/));
        buffer = "";
      }
      dispatch();
      break;
    }
    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split(/\r?\n/);
    buffer = lines.pop() || "";
    feedLines(lines);
  }
}

export async function checkWebUpdate(force = false): Promise<WebUpdateCheckResponse> {
  return requestJson<WebUpdateCheckResponse>(
    `/api/update/check${force ? "?force=1" : ""}`,
    undefined,
    { timeoutMs: 18000 },
  );
}

export async function getWebUpdateStatus(): Promise<WebUpdateStatus> {
  return requestJson<WebUpdateStatus>("/api/update/status", undefined, { timeoutMs: 8000 });
}

export async function installWebUpdate(
  version?: string,
): Promise<{ ok: boolean; status: WebUpdateStatus }> {
  return requestJson<{ ok: boolean; status: WebUpdateStatus }>(
    "/api/update/install",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(version ? { version } : {}),
    },
    { timeoutMs: 15000 },
  );
}
