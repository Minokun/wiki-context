import React, { useEffect, useRef, useState } from "react";
import { Check, ChevronDown, ChevronRight, Cpu, Eye, KeyRound, Loader2, X, Zap } from "lucide-react";
import { api } from "../api/client";
import type { AssistantConfigResponse, LlmCompilerStatus } from "../types";
import { resolveModalHydration } from "../utils/modalHydration";

interface AgentConfigModalProps {
  open: boolean;
  llmCompiler: LlmCompilerStatus | null;
  onClose: () => void;
  onSaved: (saved?: LlmCompilerStatus) => void;
  onToast: (kind: "success" | "error" | "info", msg: string) => void;
}

const DEFAULT_PRESETS = [
  {
    id: "deepseek",
    label: "DeepSeek",
    protocol: "openai",
    base_url: "https://api.deepseek.com/v1",
    model: "deepseek-chat",
  },
  {
    id: "openai",
    label: "OpenAI",
    protocol: "openai",
    base_url: "https://api.openai.com/v1",
    model: "gpt-4o-mini",
  },
  {
    id: "qwen",
    label: "通义千问 (DashScope)",
    protocol: "openai",
    base_url: "https://dashscope.aliyuncs.com/compatible-mode/v1",
    model: "qwen-plus",
  },
  {
    id: "zhipu",
    label: "智谱 GLM (BigModel)",
    protocol: "openai",
    base_url: "https://open.bigmodel.cn/api/paas/v4",
    model: "glm-4-flash",
  },
  {
    id: "anthropic",
    label: "Anthropic Claude",
    protocol: "anthropic",
    base_url: "https://api.anthropic.com/v1",
    model: "claude-sonnet-4-20250514",
  },
  {
    id: "local",
    label: "本地私有模型 (llama.cpp / vLLM / Ollama)",
    protocol: "openai",
    base_url: "http://127.0.0.1:8080/v1",
    model: "local-model",
  },
  {
    id: "custom",
    label: "自定义兼容接口",
    protocol: "openai",
    base_url: "",
    model: "",
  },
];

function isValidIpv4(host: string): number[] | null {
  const parts = host.split(".");
  if (parts.length !== 4) return null;
  const nums: number[] = [];
  for (const part of parts) {
    if (!/^\d{1,3}$/.test(part)) return null;
    const n = Number(part);
    if (!Number.isInteger(n) || n < 0 || n > 255) return null;
    nums.push(n);
  }
  return nums;
}

function isLocalOrPrivateUrl(raw: string): boolean {
  const trimmed = raw.trim();
  if (!trimmed) return false;
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return false;
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return false;
  const host = parsed.hostname.trim().toLowerCase();
  if (!host) return false;
  if (host === "localhost" || host === "::1" || host === "[::1]" || host === "0.0.0.0") {
    return true;
  }
  const v4 = isValidIpv4(host);
  if (v4) {
    const [a, b] = v4;
    if (a === 127 || a === 10) return true;
    if (a === 172 && b >= 16 && b <= 31) return true;
    if (a === 192 && b === 168) return true;
    return false;
  }
  // IPv6 ULA (fc00::/7)
  if (/^\[?f[cd][0-9a-f]{2}:/i.test(host)) return true;
  return false;
}

export const AgentConfigModal: React.FC<AgentConfigModalProps> = ({
  open,
  llmCompiler,
  onClose,
  onSaved,
  onToast,
}) => {
  const presets = llmCompiler?.presets?.length ? llmCompiler.presets : DEFAULT_PRESETS;
  const [provider, setProvider] = useState(llmCompiler?.provider || "deepseek");
  const [protocol, setProtocol] = useState(llmCompiler?.protocol || "openai");
  const [baseUrl, setBaseUrl] = useState(
    llmCompiler?.base_url || "https://api.deepseek.com/v1",
  );
  const [model, setModel] = useState(llmCompiler?.model || "deepseek-chat");
  const [apiKeyInput, setApiKeyInput] = useState("");
  const [autoSync, setAutoSync] = useState(llmCompiler?.auto_compile_on_sync ?? false);
  const [maxItems, setMaxItems] = useState(llmCompiler?.max_items_per_run ?? 0);
  const [workers, setWorkers] = useState(llmCompiler?.workers ?? 4);
  const [maxTokens, setMaxTokens] = useState(llmCompiler?.max_tokens ?? 4096);
  const [disableThinking, setDisableThinking] = useState(llmCompiler?.disable_thinking ?? false);
  const [skipCsv, setSkipCsv] = useState(llmCompiler?.skip_csv ?? true);
  const [projectRollup, setProjectRollup] = useState(llmCompiler?.project_rollup ?? true);
  const [supportsVision, setSupportsVision] = useState(llmCompiler?.supports_vision ?? false);
  const [vlmProtocol, setVlmProtocol] = useState(llmCompiler?.vlm_protocol || "openai");
  const [vlmBaseUrl, setVlmBaseUrl] = useState(llmCompiler?.vlm_base_url || "");
  const [vlmModel, setVlmModel] = useState(llmCompiler?.vlm_model || "");
  const [vlmApiKeyInput, setVlmApiKeyInput] = useState("");
  const [ocrHttpUrl, setOcrHttpUrl] = useState(llmCompiler?.ocr_http_url || "");
  const [ocrCmd, setOcrCmd] = useState(llmCompiler?.ocr_cmd || "");
  const [asrCmd, setAsrCmd] = useState(llmCompiler?.asr_cmd || "");
  const [showVisionOcr, setShowVisionOcr] = useState(false);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<{ ok: boolean; msg: string } | null>(null);

  // Assistant-side VLM configuration
  const [asstCfg, setAsstCfg] = useState<AssistantConfigResponse | null>(null);
  const [asstSupportsVision, setAsstSupportsVision] = useState(false);
  const [asstVlmMode, setAsstVlmMode] = useState<string>("inherit_compiler");
  const [asstVlmProtocol, setAsstVlmProtocol] = useState<string>("openai");
  const [asstVlmBaseUrl, setAsstVlmBaseUrl] = useState<string>("");
  const [asstVlmModel, setAsstVlmModel] = useState<string>("");
  const [asstVlmApiKey, setAsstVlmApiKey] = useState<string>("");
  const [asstClearVlmKey, setAsstClearVlmKey] = useState(false);

  const compilerHydratedRef = useRef(false);
  const asstDirtyRef = useRef(false);

  const keyOptional = provider === "local" || isLocalOrPrivateUrl(baseUrl);
  const vlmEffBaseUrl = vlmBaseUrl.trim() || baseUrl.trim();
  const vlmKeyOptional = isLocalOrPrivateUrl(vlmEffBaseUrl);
  const asstVlmKeyOptional = isLocalOrPrivateUrl(asstVlmBaseUrl.trim() || asstCfg?.base_url || baseUrl.trim());

  useEffect(() => {
    const { shouldHydrate, nextHydrated } = resolveModalHydration({
      open,
      alreadyHydrated: compilerHydratedRef.current,
      hasData: Boolean(llmCompiler),
    });
    compilerHydratedRef.current = nextHydrated;
    if (!shouldHydrate || !llmCompiler) return;
    setProvider(llmCompiler.provider || "deepseek");
    setProtocol(llmCompiler.protocol || "openai");
    setBaseUrl(llmCompiler.base_url || "https://api.deepseek.com/v1");
    setModel(llmCompiler.model || "deepseek-chat");
    setAutoSync(llmCompiler.auto_compile_on_sync ?? false);
    setMaxItems(llmCompiler.max_items_per_run ?? 0);
    setWorkers(llmCompiler.workers ?? 4);
    setMaxTokens(llmCompiler.max_tokens ?? 4096);
    setDisableThinking(llmCompiler.disable_thinking ?? llmCompiler.provider === "local");
    setSkipCsv(llmCompiler.skip_csv ?? true);
    setProjectRollup(llmCompiler.project_rollup ?? true);
    setSupportsVision(llmCompiler.supports_vision ?? false);
    setVlmProtocol(llmCompiler.vlm_protocol || "openai");
    setVlmBaseUrl(llmCompiler.vlm_base_url || "");
    setVlmModel(llmCompiler.vlm_model || "");
    setVlmApiKeyInput("");
    setOcrHttpUrl(llmCompiler.ocr_http_url || "");
    setOcrCmd(llmCompiler.ocr_cmd || "");
    setAsrCmd(llmCompiler.asr_cmd || "");
    setShowVisionOcr(false);
    setApiKeyInput("");
    setTestResult(null);
  }, [open, llmCompiler]);

  useEffect(() => {
    if (!open) {
      asstDirtyRef.current = false;
      return;
    }
    asstDirtyRef.current = false;
    let active = true;
    void api
      .getAssistantConfig({ skipRemoteProbe: true })
      .then((res) => {
        if (!active || !res.supported || res.forbidden || !res.config) return;
        const c = res.config;
        setAsstCfg(c);
        if (!asstDirtyRef.current) {
          setAsstSupportsVision(Boolean(c.supports_vision));
          setAsstVlmMode(String(c.vlm_mode || "inherit_compiler"));
          setAsstVlmProtocol(String(c.vlm_protocol || "openai"));
          setAsstVlmBaseUrl(String(c.vlm_base_url || ""));
          setAsstVlmModel(String(c.vlm_model || ""));
          setAsstVlmApiKey("");
          setAsstClearVlmKey(false);
        }
      })
      .catch(() => {
        // Non-fatal if assistant config endpoint unavailable
      });
    return () => {
      active = false;
    };
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;

  const handleSelectPreset = (presetId: string) => {
    setProvider(presetId);
    const p = presets.find((x) => x.id === presetId);
    if (p) {
      setProtocol(p.protocol || "openai");
      if (p.base_url) setBaseUrl(p.base_url);
      if (p.model) setModel(p.model);
    }
    if (presetId === "local") {
      setDisableThinking(true);
    }
    setTestResult(null);
  };

  const handleSave = async () => {
    setSaving(true);
    try {
      const saved = await api.saveLlmConfig({
        provider,
        protocol,
        base_url: baseUrl.trim(),
        model: model.trim(),
        ...(apiKeyInput.trim() ? { api_key: apiKeyInput.trim() } : {}),
        auto_compile_on_sync: autoSync,
        max_items_per_run: maxItems,
        workers,
        max_tokens: maxTokens,
        disable_thinking: disableThinking,
        skip_csv: skipCsv,
        project_rollup: projectRollup,
        supports_vision: supportsVision,
        vlm_protocol: vlmProtocol,
        vlm_base_url: vlmBaseUrl.trim(),
        vlm_model: vlmModel.trim(),
        ...(vlmApiKeyInput.trim() ? { vlm_api_key: vlmApiKeyInput.trim() } : {}),
        ocr_http_url: ocrHttpUrl.trim(),
        ocr_cmd: ocrCmd.trim(),
        asr_cmd: asrCmd.trim(),
      });
      if (asstCfg) {
        await api
          .updateAssistantLlm({
            mode: asstCfg.llm_mode === "custom" ? "custom" : "inherit",
            ...(asstCfg.llm_mode === "custom"
              ? {
                  provider: asstCfg.provider,
                  protocol: asstCfg.protocol === "anthropic" ? "anthropic" : "openai",
                  base_url: asstCfg.base_url,
                  model: asstCfg.model,
                  max_tokens: asstCfg.max_tokens,
                  disable_thinking: asstCfg.disable_thinking,
                }
              : {}),
            supports_vision: asstSupportsVision,
            vlm_mode: asstVlmMode,
            ...(asstVlmMode === "custom"
              ? {
                  vlm_protocol: asstVlmProtocol,
                  vlm_base_url: asstVlmBaseUrl.trim(),
                  vlm_model: asstVlmModel.trim(),
                  ...(asstVlmApiKey.trim() ? { vlm_api_key: asstVlmApiKey.trim() } : {}),
                  ...(asstClearVlmKey ? { clear_vlm_api_key: true } : {}),
                }
              : {}),
          })
          .catch(() => undefined);
      }
      setApiKeyInput("");
      setVlmApiKeyInput("");
      setAsstVlmApiKey("");
      onToast(
        "success",
        saved.ready
          ? `模型设置已保存（当前使用 ${saved.model}，并发 ${saved.workers ?? workers}）`
          : "设置已保存，请补充 API Key 以启用自动整理",
      );
      onSaved(saved);
      onClose();
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  };

  const handleClearKey = async () => {
    setSaving(true);
    try {
      const saved = await api.saveLlmConfig({ clear_api_key: true });
      setApiKeyInput("");
      setTestResult(null);
      onToast("info", "已清除本机保存的 API Key");
      onSaved(saved);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  };

  const handleClearVlmKey = async () => {
    setSaving(true);
    try {
      const saved = await api.saveLlmConfig({ clear_vlm_api_key: true });
      setVlmApiKeyInput("");
      onToast("info", "已清除独立视觉模型 API Key");
      onSaved(saved);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  };

  const handleTest = async () => {
    setTesting(true);
    setTestResult(null);
    try {
      const res = await api.testLlmConfig({
        provider,
        protocol,
        base_url: baseUrl.trim(),
        model: model.trim(),
        disable_thinking: disableThinking,
        ...(apiKeyInput.trim() ? { api_key: apiKeyInput.trim() } : {}),
      });
      setTestResult({
        ok: true,
        msg: `连接成功 (${res.latency_ms} ms，回复: ${res.reply})`,
      });
      if (apiKeyInput.trim() || keyOptional) {
        const saved = await api.saveLlmConfig({
          provider,
          protocol,
          base_url: baseUrl.trim(),
          model: model.trim(),
          ...(apiKeyInput.trim() ? { api_key: apiKeyInput.trim() } : {}),
          auto_compile_on_sync: autoSync,
          max_items_per_run: maxItems,
          workers,
          max_tokens: maxTokens,
          disable_thinking: disableThinking,
          skip_csv: skipCsv,
          project_rollup: projectRollup,
          supports_vision: supportsVision,
          vlm_protocol: vlmProtocol,
          vlm_base_url: vlmBaseUrl.trim(),
          vlm_model: vlmModel.trim(),
          ...(vlmApiKeyInput.trim() ? { vlm_api_key: vlmApiKeyInput.trim() } : {}),
          ocr_http_url: ocrHttpUrl.trim(),
          ocr_cmd: ocrCmd.trim(),
          asr_cmd: asrCmd.trim(),
        });
        setApiKeyInput("");
        setVlmApiKeyInput("");
        onSaved(saved);
      }
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      setTestResult({ ok: false, msg });
    } finally {
      setTesting(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4 backdrop-blur-xs"
      onClick={onClose}
    >
      <div
        className="flex max-h-[88vh] w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-[var(--border-strong)] bg-[var(--bg-surface)] text-[var(--ink-primary)] shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="flex items-start justify-between gap-3 border-b border-[var(--border-default)] bg-[var(--bg-subtle)] px-5 py-3.5">
          <div>
            <div className="flex flex-wrap items-center gap-2">
              <Cpu className="h-4 w-4 text-[var(--accent)]" />
              <h3 className="text-[14px] font-bold text-[var(--ink-primary)]">整理模型设置</h3>
              <span
                className={`rounded-md px-2 py-0.5 text-xs font-semibold ${
                  llmCompiler?.ready
                    ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300"
                    : "bg-amber-100 text-amber-900 dark:bg-amber-950/60 dark:text-amber-300"
                }`}
              >
                {llmCompiler?.ready ? "已配置" : "未配置"}
              </span>
            </div>
            <p className="mt-1 text-xs text-[var(--ink-muted)]">
              配置一次即可。添加文件夹或新增文档时，将自动用该模型整理内容摘要并更新搜索索引。
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Body */}
        <div className="flex-1 space-y-4 overflow-y-auto p-5 text-xs">
          {/* Provider Presets */}
          <div>
            <div className="mb-2 font-bold text-[var(--ink-primary)]">快捷选择模型厂商</div>
            <div className="flex flex-wrap gap-1.5">
              {presets.map((p) => {
                const active = provider === p.id;
                return (
                  <button
                    key={p.id}
                    type="button"
                    onClick={() => handleSelectPreset(p.id)}
                    className={`rounded-lg border px-3 py-1.5 font-semibold ${
                      active
                        ? "border-[var(--accent)] bg-[var(--accent)] text-white"
                        : "border-[var(--border-strong)] bg-[var(--bg-subtle)] text-[var(--ink-secondary)] hover:border-[var(--accent)]"
                    }`}
                  >
                    {p.label}
                  </button>
                );
              })}
            </div>
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                接口类型
              </label>
              <select
                value={protocol}
                onChange={(e) => setProtocol(e.target.value)}
                className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-3 py-2 text-xs text-[var(--ink-primary)]"
              >
                <option value="openai">OpenAI 兼容接口</option>
                <option value="anthropic">Anthropic 接口</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                模型名称
              </label>
              <input
                value={model}
                onChange={(e) => setModel(e.target.value)}
                placeholder="如 deepseek-chat / qwen-plus"
                className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-3 py-2 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
              />
            </div>
          </div>

          <div>
            <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
              接口地址 (Base URL)
            </label>
            <input
              value={baseUrl}
              onChange={(e) => setBaseUrl(e.target.value)}
              placeholder="https://api.deepseek.com/v1"
              className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-3 py-2 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
            />
          </div>

          <div>
            <div className="mb-1 flex items-center justify-between">
              <label className="flex items-center gap-1.5 font-medium text-[var(--ink-secondary)]">
                <KeyRound className="h-3.5 w-3.5 text-[var(--accent)]" />
                API 密钥 (API Key){keyOptional ? "（本地模型可留空）" : ""}
              </label>
              {llmCompiler?.has_api_key && (
                <span className="font-mono text-emerald-700 dark:text-emerald-400">
                  已配置: {llmCompiler.api_key_masked}
                  {llmCompiler.key_source === "saved" && (
                    <button
                      type="button"
                      onClick={() => void handleClearKey()}
                      className="ml-2 text-rose-600 underline hover:text-rose-700 dark:text-rose-400"
                    >
                      清除
                    </button>
                  )}
                </span>
              )}
            </div>
            <input
              type="password"
              value={apiKeyInput}
              onChange={(e) => setApiKeyInput(e.target.value)}
              placeholder={
                keyOptional
                  ? "本地/内网免鉴权接口可直接留空（若服务端开启了校验再填写）"
                  : llmCompiler?.has_api_key
                    ? "已配置密钥；如需更换请粘贴新 API Key，留空则保持不变"
                    : "粘贴你的 API Key（仅保存在本机）"
              }
              className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-3 py-2 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
            />
          </div>

          {/* Vision (VLM) Reuse Toggle + Collapsible Separate VLM / Local OCR Drawer */}
          <div className="space-y-2.5">
            <label className="flex cursor-pointer items-start gap-2.5 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] px-3.5 py-2.5">
              <input
                type="checkbox"
                name="supports_vision"
                checked={supportsVision}
                onChange={(e) => setSupportsVision(e.target.checked)}
                className="mt-0.5 size-4 shrink-0 cursor-pointer"
              />
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-1.5 font-semibold text-[var(--ink-primary)]">
                  <Eye className="h-3.5 w-3.5 text-[var(--accent)]" />
                  <span>当前模型支持视觉识别 (VLM)，同步扫描 PDF / 图片时直接复用此模型</span>
                </div>
                <div className="mt-0.5 text-[var(--ink-muted)]">
                  如 DeepSeek-Flash / GPT-4o / Qwen-VL / Claude 等多模态模型直接勾选即可，无需重复配置。
                </div>
              </div>
            </label>

            <div className="overflow-hidden rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)]">
              <button
                type="button"
                onClick={() => setShowVisionOcr((v) => !v)}
                className="flex w-full items-center justify-between gap-2 px-3.5 py-2.5 text-left text-xs font-semibold text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)]/60 hover:text-[var(--ink-primary)]"
              >
                <span className="inline-flex items-center gap-1.5">
                  {showVisionOcr ? (
                    <ChevronDown className="h-3.5 w-3.5" />
                  ) : (
                    <ChevronRight className="h-3.5 w-3.5" />
                  )}
                  {supportsVision
                    ? "本地 OCR / 语音转写 / 独立视觉模型设置（可选）"
                    : "单独配置多模态视觉模型 (VLM) / 本地 OCR / 语音转写（可选）"}
                </span>
                <span className="flex flex-wrap items-center gap-1.5">
                  {supportsVision ? (
                    <span className="rounded bg-emerald-100 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300">
                      VLM 复用主模型
                    </span>
                  ) : (vlmModel.trim() || llmCompiler?.vlm_ready) ? (
                    <span className="rounded bg-emerald-100 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300">
                      独立 VLM 已配
                    </span>
                  ) : null}
                  {(ocrCmd.trim() || llmCompiler?.ocr_ready) && (
                    <span className="rounded bg-sky-100 px-1.5 py-0.5 text-[10px] font-semibold text-sky-800 dark:bg-sky-950/60 dark:text-sky-300">
                      OCR 已配
                    </span>
                  )}
                  {(asrCmd.trim() || llmCompiler?.asr_ready) && (
                    <span className="rounded bg-violet-100 px-1.5 py-0.5 text-[10px] font-semibold text-violet-800 dark:bg-violet-950/60 dark:text-violet-300">
                      ASR 已配
                    </span>
                  )}
                </span>
              </button>

              {showVisionOcr && (
                <div className="space-y-3.5 border-t border-[var(--border-default)] bg-[var(--bg-surface)]/70 p-3.5">
                  {/* A. Separate Multimodal VLM */}
                  <div className="space-y-2.5">
                    <div className="font-bold text-[var(--ink-primary)]">
                      A. 独立多模态视觉模型 (VLM)
                    </div>
                    {supportsVision ? (
                      <div className="rounded-lg border border-emerald-200 bg-emerald-50/60 px-3 py-2 text-[11px] text-emerald-900 dark:border-emerald-800/70 dark:bg-emerald-950/30 dark:text-emerald-200">
                        当前已勾选复用主模型（<code className="font-mono">{model || "未填写"}</code>）进行视觉识别；如果主模型是纯文本模型、需要单独指定另一款视觉模型，取消上方勾选即可在此配置。
                      </div>
                    ) : (
                      <div className="space-y-2.5">
                        <p className="text-[11px] text-[var(--ink-muted)]">
                          当上方整理模型为纯文本模型（如 DeepSeek-V3 / R1）时，可在此单独指定多模态模型，用于在同步扫描件 PDF 或图表时转写为 Markdown。
                        </p>
                        <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                          <div>
                            <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                              视觉模型接口类型
                            </label>
                            <select
                              value={vlmProtocol}
                              onChange={(e) => setVlmProtocol(e.target.value)}
                              className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
                            >
                              <option value="openai">OpenAI 兼容接口</option>
                              <option value="anthropic">Anthropic 接口</option>
                            </select>
                          </div>
                          <div>
                            <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                              视觉模型名称
                            </label>
                            <input
                              value={vlmModel}
                              onChange={(e) => setVlmModel(e.target.value)}
                              placeholder="如 qwen-vl-max / gpt-4o-mini / qwen2.5vl"
                              className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                            />
                          </div>
                        </div>
                        <div>
                          <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                            视觉模型接口地址 (Base URL，可选)
                          </label>
                          <input
                            value={vlmBaseUrl}
                            onChange={(e) => setVlmBaseUrl(e.target.value)}
                            placeholder={`留空则复用主模型地址 (${baseUrl || "https://api.openai.com/v1"})`}
                            className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                          />
                        </div>
                        <div>
                          <div className="mb-1 flex items-center justify-between">
                            <label className="font-medium text-[var(--ink-secondary)]">
                              视觉模型 API Key{vlmKeyOptional ? "（本地模型可留空）" : "（可选）"}
                            </label>
                            {llmCompiler?.has_vlm_api_key && (
                              <span className="font-mono text-[11px] text-emerald-700 dark:text-emerald-400">
                                已配置: {llmCompiler.vlm_api_key_masked}
                                <button
                                  type="button"
                                  onClick={() => void handleClearVlmKey()}
                                  className="ml-2 text-rose-600 underline hover:text-rose-700 dark:text-rose-400"
                                >
                                  清除
                                </button>
                              </span>
                            )}
                          </div>
                          <input
                            type="password"
                            value={vlmApiKeyInput}
                            onChange={(e) => setVlmApiKeyInput(e.target.value)}
                            placeholder={
                              vlmKeyOptional
                                ? "本地/内网接口可免填"
                                : llmCompiler?.has_vlm_api_key
                                  ? "已配置独立 Key；留空保持不变"
                                  : "留空则复用主模型 Key（同厂商接口可直接留空）"
                            }
                            className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                          />
                        </div>
                      </div>
                    )}
                  </div>

                  {/* B. External OCR (HTTP Service or Local Command) */}
                  <div className="space-y-2 border-t border-[var(--border-default)] pt-3">
                    <div className="font-bold text-[var(--ink-primary)]">
                      B. 专用 OCR 服务（可选，独立于 VLM）
                    </div>
                    <p className="text-[11px] text-[var(--ink-muted)]">
                      专用于扫描件/复杂表格识别的 HTTP OCR 服务（如 MinerU / DGX OCR 框架）或本地命令，与 VLM 互不冲突；不填也能正常使用本地原生提取与多模态读图。
                    </p>
                    <div>
                      <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                        HTTP OCR 服务地址（推荐）
                      </label>
                      <input
                        value={ocrHttpUrl}
                        onChange={(e) => setOcrHttpUrl(e.target.value)}
                        placeholder="例如: http://192.168.1.90:8000（支持内网 HTTP / HTTPS，留空则仅使用多模态大模型或本机提取）"
                        className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                      />
                    </div>
                    <div>
                      <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                        外部本地 OCR 命令（兼容旧配置）
                      </label>
                      <input
                        value={ocrCmd}
                        onChange={(e) => setOcrCmd(e.target.value)}
                        placeholder="例如: mineru -p {input} -o {output}（支持 {input} / {output} 占位符）"
                        className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                      />
                    </div>
                  </div>

                  {/* C. External Local ASR Command */}
                  <div className="space-y-1.5 border-t border-[var(--border-default)] pt-3">
                    <div className="font-bold text-[var(--ink-primary)]">
                      C. 外部本地音频转写 ASR 命令（可选）
                    </div>
                    <p className="text-[11px] text-[var(--ink-muted)]">
                      专用于音频文件（mp3 / wav / m4a 等）离线转写为文本的本地工具（如 Whisper CLI），支持 {"{input}"} / {"{output}"} 占位符。
                    </p>
                    <input
                      value={asrCmd}
                      onChange={(e) => setAsrCmd(e.target.value)}
                      placeholder="例如: whisper {input} --output_format txt --output_dir {output}"
                      className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                    />
                  </div>
                </div>
              )}
            </div>
          </div>

          {/* Assistant-Side Visual (VLM) Reading Policy */}
          <div className="space-y-3 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-3.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1.5 font-bold text-[var(--ink-primary)]">
                <Eye className="h-3.5 w-3.5 text-[var(--accent)]" />
                <span>问答侧视觉读图配置 (Assistant VLM)</span>
              </div>
              {asstCfg && (
                <span
                  className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                    asstCfg.vlm_ready || asstCfg.visual_ready_for_session
                      ? "bg-emerald-100 text-emerald-800 dark:bg-emerald-950/60 dark:text-emerald-300"
                      : "bg-[var(--bg-muted)] text-[var(--ink-muted)]"
                  }`}
                >
                  {asstCfg.vlm_ready || asstCfg.visual_ready_for_session ? "视觉读图就绪" : "纯文本模式"}
                </span>
              )}
            </div>

            <label className="flex cursor-pointer items-start gap-2.5">
              <input
                type="checkbox"
                name="assistant_supports_vision"
                checked={asstSupportsVision}
                onChange={(e) => {
                  asstDirtyRef.current = true;
                  setAsstSupportsVision(e.target.checked);
                }}
                className="mt-0.5 size-4 shrink-0 cursor-pointer"
              />
              <div className="min-w-0 flex-1">
                <div className="font-semibold text-[var(--ink-primary)]">
                  问答主模型原生支持视觉 (supports_vision)
                </div>
                <div className="mt-0.5 text-[var(--ink-muted)]">
                  开启后，支持将 PDF 页面图或架构原图直接注入当前问答会话；若主模型为纯文本，请在下方选择独立 VLM 旁路。
                </div>
              </div>
            </label>

            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              {[
                { id: "inherit_compiler", title: "继承编译器 VLM", desc: "跟随上方整理侧 VLM 设置" },
                { id: "reuse_main", title: "复用问答主模型", desc: "直接调用当前问答主模型读图" },
                { id: "custom", title: "自定义独立 VLM", desc: "为问答单独指定多模态模型" },
                { id: "disabled", title: "禁用问答读图", desc: "仅使用纯文本检索与文字摘要" },
              ].map((opt) => (
                <button
                  key={opt.id}
                  type="button"
                  onClick={() => {
                    asstDirtyRef.current = true;
                    setAsstVlmMode(opt.id);
                  }}
                  className={`rounded-xl border px-3 py-2 text-left transition-colors ${
                    asstVlmMode === opt.id
                      ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                      : "border-[var(--border-default)] bg-[var(--bg-surface)] text-[var(--ink-secondary)] hover:border-[var(--border-strong)]"
                  }`}
                >
                  <div className="font-bold">{opt.title}</div>
                  <div className="mt-0.5 text-[10.5px] opacity-80">{opt.desc}</div>
                </button>
              ))}
            </div>

            {asstVlmMode === "custom" && (
              <div className="space-y-2.5 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-3">
                <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                  <div>
                    <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                      问答 VLM 接口类型
                    </label>
                    <select
                      value={asstVlmProtocol}
                      onChange={(e) => {
                        asstDirtyRef.current = true;
                        setAsstVlmProtocol(e.target.value);
                      }}
                      className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
                    >
                      <option value="openai">OpenAI 兼容接口</option>
                      <option value="anthropic">Anthropic 接口</option>
                    </select>
                  </div>
                  <div>
                    <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                      问答 VLM 模型名称
                    </label>
                    <input
                      value={asstVlmModel}
                      onChange={(e) => {
                        asstDirtyRef.current = true;
                        setAsstVlmModel(e.target.value);
                      }}
                      placeholder="如 qwen-vl-max / gpt-4o / qwen2.5vl"
                      className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-2.5 py-1.5 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                    />
                  </div>
                </div>
                <div>
                  <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                    问答 VLM 接口地址 (Base URL)
                  </label>
                  <input
                    value={asstVlmBaseUrl}
                    onChange={(e) => {
                      asstDirtyRef.current = true;
                      setAsstVlmBaseUrl(e.target.value);
                    }}
                    placeholder="如 http://127.0.0.1:8080/v1 或 https://dashscope.aliyuncs.com/compatible-mode/v1"
                    className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-2.5 py-1.5 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none"
                  />
                </div>
                <div>
                  <div className="mb-1 flex items-center justify-between">
                    <label className="font-medium text-[var(--ink-secondary)]">
                      问答 VLM API Key{asstVlmKeyOptional ? "（本地模型可留空）" : "（可选）"}
                    </label>
                    {asstCfg?.has_vlm_api_key && (
                      <label className="inline-flex items-center gap-1 text-[11px] text-[var(--ink-muted)]">
                        <input
                          type="checkbox"
                          checked={asstClearVlmKey}
                          onChange={(e) => {
                            asstDirtyRef.current = true;
                            setAsstClearVlmKey(e.target.checked);
                          }}
                        />
                        清除 ({asstCfg.vlm_api_key_masked || "已配"})
                      </label>
                    )}
                  </div>
                  <input
                    type="password"
                    disabled={asstClearVlmKey}
                    value={asstVlmApiKey}
                    onChange={(e) => {
                      asstDirtyRef.current = true;
                      setAsstVlmApiKey(e.target.value);
                    }}
                    placeholder={
                      asstVlmKeyOptional
                        ? "本地/内网接口可免填"
                        : asstCfg?.has_vlm_api_key
                          ? "已配置独立密钥；留空保持不变"
                          : "输入独立 VLM API Key（留空则尝试复用主 Key）"
                    }
                    className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-subtle)] px-2.5 py-1.5 font-mono text-xs text-[var(--ink-primary)] focus:border-[var(--accent)] focus:outline-none disabled:opacity-50"
                  />
                </div>
              </div>
            )}
          </div>

          {/* Global Automation Policy */}
          <div className="space-y-3 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-3.5">
            <div className="font-bold text-[var(--ink-primary)]">自动整理与吞吐设置</div>
            <label className="flex min-h-[44px] cursor-pointer items-start gap-2.5 py-1">
              <input
                type="checkbox"
                name="auto_compile_on_sync"
                checked={autoSync}
                onChange={(e) => setAutoSync(e.target.checked)}
                className="mt-0.5 size-4 shrink-0 cursor-pointer"
              />
              <div>
                <div className="font-semibold text-[var(--ink-primary)]">
                  添加或更新文档后，自动用大模型整理摘要
                </div>
                <div className="mt-0.5 text-[var(--ink-muted)]">
                  关闭后只更新基础搜索索引，需要时可在知识库页面手动点击整理。
                </div>
              </div>
            </label>

            <label className="flex min-h-[44px] cursor-pointer items-start gap-2.5 border-t border-[var(--border-subtle)] pt-2.5 py-1">
              <input
                type="checkbox"
                name="skip_csv"
                checked={skipCsv}
                onChange={(e) => setSkipCsv(e.target.checked)}
                className="mt-0.5 size-4 shrink-0 cursor-pointer"
              />
              <div>
                <div className="font-semibold text-[var(--ink-primary)]">
                  跳过纯 CSV / TSV 数据表（默认开启，推荐）
                </div>
                <div className="mt-0.5 text-[var(--ink-muted)]">
                  表格已在 FTS5 索引中支持带表头精确检索；跳过文字改写可大幅节省调用并提升摘要信噪比（若全库仅有表格则自动保留）。
                </div>
              </div>
            </label>

            <label className="flex min-h-[44px] cursor-pointer items-start gap-2.5 border-t border-[var(--border-subtle)] pt-2.5 py-1">
              <input
                type="checkbox"
                name="project_rollup"
                checked={projectRollup}
                onChange={(e) => setProjectRollup(e.target.checked)}
                className="mt-0.5 size-4 shrink-0 cursor-pointer"
              />
              <div>
                <div className="font-semibold text-[var(--ink-primary)]">
                  大型工程目录自动聚合为《项目总览》（默认开启，推荐）
                </div>
                <div className="mt-0.5 text-[var(--ink-muted)]">
                  当 <code className="font-mono">svn/</code> 下的单个工程超过 8 份文档时，按权重精选核心方案浓缩为 1 篇总览页，避免拆成大量零碎子页。
                </div>
              </div>
            </label>

            <label className="flex min-h-[44px] cursor-pointer items-start gap-2.5 border-t border-[var(--border-subtle)] pt-2.5 py-1">
              <input
                type="checkbox"
                name="disable_thinking"
                checked={disableThinking}
                onChange={(e) => setDisableThinking(e.target.checked)}
                className="mt-0.5 size-4 shrink-0 cursor-pointer"
              />
              <div>
                <div className="font-semibold text-[var(--ink-primary)]">
                  关闭模型思考链（推荐本地推理模型开启）
                </div>
                <div className="mt-0.5 text-[var(--ink-muted)]">
                  发送 <code className="font-mono">enable_thinking=false</code> 跳过冗长思考过程，显著提升 Qwen3 / DeepSeek-R1 等模型整理速度（不支持时自动降级）。
                </div>
              </div>
            </label>

            <div className="grid grid-cols-1 gap-2.5 border-t border-[var(--border-subtle)] pt-2.5 sm:grid-cols-3">
              <div>
                <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                  单次整理范围
                </label>
                <select
                  value={maxItems}
                  onChange={(e) => setMaxItems(Number(e.target.value))}
                  className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
                >
                  <option value={0}>全部跑完（不限，推荐）</option>
                  <option value={15}>每次最多 15 篇</option>
                  <option value={30}>每次最多 30 篇</option>
                  <option value={60}>每次最多 60 篇</option>
                  <option value={100}>每次最多 100 篇</option>
                  <option value={300}>每次最多 300 篇</option>
                  <option value={500}>每次最多 500 篇</option>
                </select>
              </div>
              <div>
                <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                  并发整理数
                </label>
                <select
                  value={workers}
                  onChange={(e) => setWorkers(Number(e.target.value))}
                  className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
                >
                  <option value={1}>1 路（串行）</option>
                  <option value={2}>2 路并发</option>
                  <option value={4}>4 路并发（推荐）</option>
                  <option value={6}>6 路并发</option>
                  <option value={8}>8 路并发</option>
                </select>
              </div>
              <div>
                <label className="mb-1 block font-medium text-[var(--ink-secondary)]">
                  单页输出上限
                </label>
                <select
                  value={maxTokens}
                  onChange={(e) => setMaxTokens(Number(e.target.value))}
                  className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-2.5 py-1.5 text-xs text-[var(--ink-primary)]"
                >
                  {![1800, 3000, 4096, 8192, 16384].includes(maxTokens) && (
                    <option value={maxTokens}>{maxTokens} tokens（当前）</option>
                  )}
                  <option value={1800}>1800 tokens（极简）</option>
                  <option value={3000}>3000 tokens（详尽）</option>
                  <option value={4096}>4096 tokens（推荐）</option>
                  <option value={8192}>8192 tokens（思考模型）</option>
                  <option value={16384}>16384 tokens（超长推理）</option>
                </select>
              </div>
            </div>
          </div>

          {testResult && (
            <div
              className={`rounded-lg border px-3 py-2 font-mono text-xs ${
                testResult.ok
                  ? "border-emerald-300 bg-emerald-50 text-emerald-800 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-300"
                  : "border-rose-300 bg-rose-50 text-rose-800 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300"
              }`}
            >
              {testResult.msg}
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border-default)] bg-[var(--bg-subtle)] px-5 py-3 text-xs">
          <button
            type="button"
            disabled={testing}
            onClick={() => void handleTest()}
            className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3.5 py-1.5 font-semibold text-[var(--ink-secondary)] hover:border-[var(--accent)] hover:text-[var(--accent)] disabled:opacity-50"
          >
            {testing ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Zap className="h-3.5 w-3.5 text-[var(--accent)]" />
            )}
            测试连接
          </button>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg px-3 py-1.5 font-medium text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
            >
              取消
            </button>
            <button
              type="button"
              disabled={saving}
              onClick={() => void handleSave()}
              className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-4 py-1.5 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
            >
              <Check className="h-3.5 w-3.5" /> 保存设置
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};
