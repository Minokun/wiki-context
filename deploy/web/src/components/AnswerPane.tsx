import React, { useState } from "react";
import {
  AlertTriangle,
  Bot,
  Check,
  Copy,
  CornerDownLeft,
  Lock,
  RotateCcw,
  ShieldCheck,
  Square,
} from "lucide-react";
import { copyToClipboard } from "../platform/adapter";
import type {
  AssistantCitation,
  AssistantConfigResponse,
  AssistantTurn,
  AssistantVaultAuth,
} from "../types";

interface AnswerPaneProps {
  vaultId: string;
  vaultName: string;
  perspectiveLabel: string;
  assistantSupported: boolean;
  assistantForbiddenReason?: string;
  assistantConfig: AssistantConfigResponse | null;
  vaultAuth: AssistantVaultAuth | null;
  turns: AssistantTurn[];
  streaming: boolean;
  onEnableVault: () => Promise<void>;
  onDisableVault: () => Promise<void>;
  onFollowUp: (q: string) => void;
  onStop: () => void;
  onReset: () => void;
  onClickCitation: (citation: AssistantCitation) => void;
  onToast: (kind: "success" | "error" | "info", msg: string) => void;
}

/**
 * Render safe React text nodes only (zero innerHTML).
 * Splits fenced code blocks first, then inline code, **bold**, and valid [n] / [1, 2] citation buttons.
 */
function renderSafeAnswerText(
  text: string,
  citations: AssistantCitation[],
  onClickCitation: (c: AssistantCitation) => void,
): React.ReactNode {
  if (!text) return null;
  const citeMap = new Map<number, AssistantCitation>();
  for (const c of citations) {
    citeMap.set(c.n, c);
  }

  const renderInline = (segment: string, keyPrefix: string): React.ReactNode[] => {
    const out: React.ReactNode[] = [];
    // Match `inline code`, **bold**, or [n] / [1, 2] / [1、2]
    const tokenRe = /(`[^`\n]+`|\*\*[^*\n]+\*\*|\[(?:\d+(?:\s*[,，、]\s*\d+)*)\])/g;
    let last = 0;
    let m: RegExpExecArray | null;
    let idx = 0;
    while ((m = tokenRe.exec(segment)) !== null) {
      if (m.index > last) {
        out.push(segment.slice(last, m.index));
      }
      const tok = m[0];
      if (tok.startsWith("`") && tok.endsWith("`")) {
        out.push(
          <code
            key={`${keyPrefix}-c-${idx++}`}
            className="rounded bg-[var(--bg-muted)] px-1 py-0.5 font-mono text-[12px] text-[var(--ink-primary)]"
          >
            {tok.slice(1, -1)}
          </code>,
        );
      } else if (tok.startsWith("**") && tok.endsWith("**")) {
        out.push(
          <strong key={`${keyPrefix}-b-${idx++}`} className="font-semibold text-[var(--ink-primary)]">
            {tok.slice(2, -2)}
          </strong>,
        );
      } else {
        const nums = tok
          .slice(1, -1)
          .split(/[,，、]/)
          .map((s) => Number(s.trim()))
          .filter((n) => Number.isInteger(n) && citeMap.has(n));
        if (nums.length === 0) {
          out.push(tok);
        } else {
          out.push(
            <span key={`${keyPrefix}-refgrp-${idx++}`} className="inline-flex items-center gap-0.5 align-baseline">
              {nums.map((num, nIdx) => {
                const cit = citeMap.get(num)!;
                return (
                  <button
                    key={`${keyPrefix}-ref-${idx}-${nIdx}`}
                    type="button"
                    title={`定位引用 [${num}]：${cit.source}`}
                    onClick={() => onClickCitation(cit)}
                    className="mx-0.5 inline-flex items-center rounded bg-[var(--accent-soft)] px-1.5 py-0.2 font-mono text-[11px] font-semibold text-[var(--accent)] hover:underline"
                  >
                    [{num}]
                  </button>
                );
              })}
            </span>,
          );
        }
      }
      last = tokenRe.lastIndex;
    }
    if (last < segment.length) {
      out.push(segment.slice(last));
    }
    return out;
  };

  // Split fenced code blocks ```...```
  const parts = text.split(/(```[\s\S]*?```)/g);
  return parts.map((part, i) => {
    if (part.startsWith("```") && part.endsWith("```") && part.length >= 6) {
      const inner = part.slice(3, -3).replace(/^[a-zA-Z0-9_-]+\r?\n/, "");
      return (
        <pre
          key={`pre-${i}`}
          className="my-2 overflow-x-auto rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] p-2.5 font-mono text-[12px] leading-relaxed text-[var(--ink-primary)]"
        >
          <code>{inner}</code>
        </pre>
      );
    }
    return (
      <span key={`txt-${i}`} className="whitespace-pre-wrap break-words">
        {renderInline(part, `seg-${i}`)}
      </span>
    );
  });
}

export const AnswerPane: React.FC<AnswerPaneProps> = ({
  vaultId,
  vaultName,
  perspectiveLabel,
  assistantSupported,
  assistantForbiddenReason,
  assistantConfig,
  vaultAuth,
  turns,
  streaming,
  onEnableVault,
  onDisableVault,
  onFollowUp,
  onStop,
  onReset,
  onClickCitation,
  onToast,
}) => {
  const [followUp, setFollowUp] = useState("");
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [toggling, setToggling] = useState(false);
  const [copiedId, setCopiedId] = useState<string | null>(null);

  const handleConfirmEnable = async () => {
    setToggling(true);
    try {
      await onEnableVault();
      setConfirmOpen(false);
    } finally {
      setToggling(false);
    }
  };

  const handleDisable = async () => {
    setToggling(true);
    try {
      await onDisableVault();
    } finally {
      setToggling(false);
    }
  };

  const handleCopy = async (turn: AssistantTurn) => {
    if (!turn.answer) return;
    const ok = await copyToClipboard(turn.answer);
    if (ok) {
      setCopiedId(turn.id);
      setTimeout(() => setCopiedId(null), 1600);
      onToast("info", "已复制回答内容");
    }
  };

  if (!assistantSupported) {
    return (
      <div className="rounded-xl border border-amber-200 bg-amber-50/70 p-4 text-xs text-amber-900 dark:border-amber-800 dark:bg-amber-950/35 dark:text-amber-200">
        当前后台守护进程版本较旧，未提供内置问答接口；请重启桌面端或 `wctx ui` 服务后再使用智能问答。
      </div>
    );
  }

  if (assistantForbiddenReason) {
    return (
      <div className="rounded-xl border border-rose-200 bg-rose-50/70 p-4 text-xs text-rose-900 dark:border-rose-800 dark:bg-rose-950/35 dark:text-rose-200">
        <div className="flex items-center gap-1.5 font-semibold">
          <Lock className="h-4 w-4" />
          非本机回环绑定下已禁用内置问答
        </div>
        <p className="mt-1 opacity-90">{assistantForbiddenReason}</p>
      </div>
    );
  }

  const authorized = Boolean(vaultAuth?.authorized);
  const needsReconfirm = Boolean(vaultAuth?.needs_reconfirm);
  const blockedReason = vaultAuth?.blocked_reason || "";
  const llmReady = Boolean(assistantConfig?.llm_ready);

  return (
    <div className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] shadow-2xs">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-4 py-2.5">
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span className="inline-flex items-center gap-1.5 font-bold text-[var(--ink-primary)]">
            <Bot className="h-4 w-4 text-[var(--accent)]" />
            知识库问答
          </span>
          <span className="rounded bg-[var(--bg-muted)] px-2 py-0.5 font-medium text-[var(--ink-secondary)]">
            视角：{perspectiveLabel}
          </span>
          {assistantConfig?.model && (
            <span className="rounded bg-[var(--bg-muted)] px-2 py-0.5 font-mono text-[11px] text-[var(--ink-secondary)]">
              {assistantConfig.model}
            </span>
          )}
        </div>

        <div className="flex items-center gap-2 text-xs">
          {authorized && (
            <button
              type="button"
              disabled={toggling || streaming}
              onClick={() => void handleDisable()}
              className="rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] disabled:opacity-50"
            >
              关闭该库问答
            </button>
          )}
          {turns.length > 0 && (
            <button
              type="button"
              disabled={streaming}
              onClick={onReset}
              className="inline-flex items-center gap-1 rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] disabled:opacity-50"
            >
              <RotateCcw className="h-3 w-3" />
              新话题
            </button>
          )}
        </div>
      </div>

      {/* Authorization Gate */}
      {!authorized ? (
        <div className="space-y-3 p-4 text-xs">
          {!llmReady ? (
            <div className="flex items-start gap-2 text-amber-800 dark:text-amber-300">
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
              <div>
                <div className="font-semibold">尚未配置可用的大模型</div>
                <p className="mt-0.5 text-[var(--ink-secondary)]">
                  请先在右上角或「设置」中配置并测试整理模型（LLM），再为知识库「{vaultName}」开启问答。
                </p>
              </div>
            </div>
          ) : blockedReason ? (
            <div className="flex items-start gap-2 text-rose-700 dark:text-rose-300">
              <Lock className="mt-0.5 h-4 w-4 shrink-0" />
              <div>
                <div className="font-semibold">当前模型不符合该敏感库的外发限制</div>
                <p className="mt-0.5 text-[var(--ink-secondary)]">{blockedReason}</p>
              </div>
            </div>
          ) : (
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="space-y-1">
                <div className="flex items-center gap-1.5 font-semibold text-[var(--ink-primary)]">
                  <ShieldCheck className="h-4 w-4 text-[var(--accent)]" />
                  {needsReconfirm
                    ? "当前模型或接口地址已变更，需重新确认授权"
                    : `知识库「${vaultName}」尚未开启问答`}
                </div>
                <p className="text-[var(--ink-secondary)]">
                  开启后仅在您点击提问或追问时，将当前视角命中的证据片段发送给{" "}
                  <code className="font-mono">{assistantConfig?.base_url}</code>（模型{" "}
                  <code className="font-mono">{assistantConfig?.model}</code>）。
                </p>
              </div>
              <button
                type="button"
                onClick={() => setConfirmOpen(true)}
                className="inline-flex h-8 items-center gap-1.5 rounded-lg bg-[var(--accent)] px-3.5 text-xs font-semibold text-white hover:bg-[var(--accent-hover)]"
              >
                {needsReconfirm ? "重新确认授权" : "开启问答"}
              </button>
            </div>
          )}

          {confirmOpen && (
            <div className="rounded-lg border border-[var(--border-strong)] bg-[var(--bg-subtle)] p-3.5 space-y-2.5">
              <div className="font-bold text-[var(--ink-primary)]">
                确认将「{vaultName}」开启内置问答
              </div>
              <div className="space-y-1 text-[var(--ink-secondary)]">
                <div>
                  目标地址：<code className="font-mono text-[var(--ink-primary)]">{assistantConfig?.base_url}</code>
                </div>
                <div>
                  模型名称：<code className="font-mono text-[var(--ink-primary)]">{assistantConfig?.model}</code>
                </div>
                <p className="text-[11px] text-amber-700 dark:text-amber-300">
                  提示：即使填写本机地址，若该地址为本地转发代理，仍可能向外部转发数据；确认仅在显式提问时外发所选视角的检索片段。
                </p>
              </div>
              <div className="flex items-center justify-end gap-2">
                <button
                  type="button"
                  disabled={toggling}
                  onClick={() => setConfirmOpen(false)}
                  className="h-7 rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-3 text-xs font-medium text-[var(--ink-secondary)]"
                >
                  取消
                </button>
                <button
                  type="button"
                  disabled={toggling}
                  onClick={() => void handleConfirmEnable()}
                  className="h-7 rounded-md bg-[var(--accent)] px-3 text-xs font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                >
                  {toggling ? "开启中..." : "确认开启"}
                </button>
              </div>
            </div>
          )}
        </div>
      ) : turns.length === 0 ? (
        <div className="px-4 py-4 text-xs text-[var(--ink-secondary)]">
          已在当前知识库开启问答（库 ID：<code className="font-mono">{vaultId}</code>）。在上方输入问题并提交即可生成带编号出处的回答；切换知识库、视角或点击示例词只刷新下方证据，不会自动调用模型。
        </div>
      ) : (
        <div className="divide-y divide-[var(--border-subtle)]">
          {turns.map((turn) => (
            <div key={turn.id} className="space-y-2.5 px-4 py-3.5">
              <div className="flex items-center justify-between gap-2 text-xs">
                <div className="font-semibold text-[var(--ink-primary)]">
                  问：{turn.question}
                </div>
                <div className="flex shrink-0 items-center gap-2">
                  {turn.streaming ? (
                    <button
                      type="button"
                      onClick={onStop}
                      className="inline-flex items-center gap-1 rounded-md border border-rose-300 bg-rose-50 px-2 py-0.5 text-[11px] font-semibold text-rose-700 hover:bg-rose-100 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300"
                    >
                      <Square className="h-3 w-3" />
                      停止
                    </button>
                  ) : (
                    turn.answer && (
                      <button
                        type="button"
                        onClick={() => void handleCopy(turn)}
                        className="inline-flex items-center gap-1 text-[11px] font-semibold text-[var(--accent)] hover:underline"
                      >
                        {copiedId === turn.id ? (
                          <Check className="h-3 w-3 text-emerald-500" />
                        ) : (
                          <Copy className="h-3 w-3" />
                        )}
                        {copiedId === turn.id ? "已复制" : "复制"}
                      </button>
                    )
                  )}
                </div>
              </div>

              {turn.thinking && !turn.answer && (
                <div className="text-xs italic text-[var(--ink-muted)]">正在思考中...</div>
              )}

              {turn.answer && (
                <div className="text-[13.5px] leading-relaxed text-[var(--ink-primary)]">
                  {renderSafeAnswerText(turn.answer, turn.citations, onClickCitation)}
                  {turn.streaming && (
                    <span className="ml-1 inline-block h-3.5 w-1.5 animate-pulse bg-[var(--accent)] align-middle" />
                  )}
                </div>
              )}

              {turn.error && (
                <div className="rounded-lg border border-rose-200 bg-rose-50/70 px-3 py-2 text-xs text-rose-800 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300">
                  {turn.error}
                </div>
              )}

              {turn.meta && (
                <div className="flex flex-wrap items-center gap-2 text-[11px] text-[var(--ink-muted)]">
                  <span>耗时 {(turn.meta.elapsed_ms / 1000).toFixed(2)} s</span>
                  <span>·</span>
                  <span>通道 {turn.meta.channel}</span>
                  <span>·</span>
                  <span>{turn.meta.chars} 字</span>
                  {turn.meta.truncated && (
                    <span className="rounded bg-amber-100 px-1.5 py-0.5 font-medium text-amber-800 dark:bg-amber-950/60 dark:text-amber-300">
                      输出达到上限已截断
                    </span>
                  )}
                </div>
              )}
            </div>
          ))}

          {/* Follow-up Input */}
          <form
            onSubmit={(e) => {
              e.preventDefault();
              const q = followUp.trim();
              if (!q || streaming) return;
              setFollowUp("");
              onFollowUp(q);
            }}
            className="flex items-center gap-2 bg-[var(--bg-subtle)] px-4 py-2.5"
          >
            <input
              value={followUp}
              onChange={(e) => setFollowUp(e.target.value)}
              disabled={streaming}
              placeholder="基于以上内容继续追问（最多携带最近 3 轮对话）..."
              className="h-8 flex-1 rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 text-xs text-[var(--ink-primary)] placeholder:text-[var(--ink-muted)] focus:border-[var(--accent)] focus:outline-none disabled:opacity-60"
            />
            <button
              type="submit"
              disabled={streaming || !followUp.trim()}
              className="inline-flex h-8 items-center gap-1 rounded-lg bg-[var(--accent)] px-3 text-xs font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
            >
              <CornerDownLeft className="h-3.5 w-3.5" />
              追问
            </button>
          </form>
        </div>
      )}
    </div>
  );
};
