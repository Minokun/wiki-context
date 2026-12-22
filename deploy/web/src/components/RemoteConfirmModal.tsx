import React, { useEffect, useId, useRef, useState } from "react";
import { AlertTriangle, FileText, X } from "lucide-react";
import type { DomainProfile } from "../types";

interface RemoteConfirmModalProps {
  open: boolean;
  mode: "confirm" | "description";
  vaultId: string;
  vaultName: string;
  gatewayModelBase?: string;
  gatewayModelName?: string;
  domainProfile?: Partial<DomainProfile> | null;
  initialDescription?: string;
  onClose: () => void;
  onConfirmAndEnable?: (vaultId: string, description: string) => Promise<void>;
  onSaveDescription: (vaultId: string, description: string) => Promise<void>;
}

export const RemoteConfirmModal: React.FC<RemoteConfirmModalProps> = ({
  open,
  mode,
  vaultId,
  vaultName,
  gatewayModelBase = "",
  gatewayModelName = "",
  domainProfile,
  initialDescription = "",
  onClose,
  onConfirmAndEnable,
  onSaveDescription,
}) => {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const titleId = useId();
  const [desc, setDesc] = useState(initialDescription);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    setDesc(initialDescription || "");
  }, [initialDescription, vaultId, open]);

  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    if (open && !dlg.open) {
      dlg.showModal();
    } else if (!open && dlg.open) {
      dlg.close();
    }
  }, [open]);

  // Light-dismiss fallback for browsers without native closedby="any"
  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    if ("closedBy" in HTMLDialogElement.prototype) return;
    let pressedOutside = false;
    const isOutside = (e: PointerEvent) => {
      const r = dlg.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    const onDown = (e: PointerEvent) => {
      pressedOutside = isOutside(e);
    };
    const onUp = (e: PointerEvent) => {
      if (pressedOutside && isOutside(e)) onClose();
    };
    dlg.addEventListener("pointerdown", onDown);
    dlg.addEventListener("pointerup", onUp);
    return () => {
      dlg.removeEventListener("pointerdown", onDown);
      dlg.removeEventListener("pointerup", onUp);
    };
  }, [onClose]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!vaultId || submitting) return;
    setSubmitting(true);
    try {
      const trimmed = desc.trim().slice(0, 120);
      if (mode === "confirm" && onConfirmAndEnable) {
        if (trimmed !== (initialDescription || "").trim()) {
          await onSaveDescription(vaultId, trimmed);
        }
        await onConfirmAndEnable(vaultId, trimmed);
      } else {
        await onSaveDescription(vaultId, trimmed);
      }
      onClose();
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby={titleId}
      onClose={onClose}
      {...({ closedby: "any" } as Record<string, string>)}
      className="m-auto w-[min(92vw,460px)] rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-0 text-[var(--ink-primary)] shadow-2xl"
    >
      <form onSubmit={(e) => void handleSubmit(e)} className="divide-y divide-[var(--border-subtle)]">
        <div className="flex items-center justify-between px-5 py-3.5">
          <h1 id={titleId} className="flex items-center gap-2 text-sm font-bold text-[var(--ink-primary)]">
            {mode === "confirm" ? (
              <>
                <AlertTriangle className="h-4 w-4 text-amber-500" />
                <span>确认开启远端未声明库「{vaultName}」</span>
              </>
            ) : (
              <>
                <FileText className="h-4 w-4 text-[var(--accent)]" />
                <span>编辑远端库补充描述「{vaultName}」</span>
              </>
            )}
          </h1>
          <button
            type="button"
            aria-label="关闭弹窗"
            onClick={onClose}
            className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="space-y-3 px-5 py-4 text-xs">
          {mode === "confirm" && (
            <div className="space-y-1.5 rounded-xl border border-amber-200 bg-amber-50/80 p-3 text-amber-900 dark:border-amber-800/80 dark:bg-amber-950/35 dark:text-amber-200">
              <div className="font-semibold">提供方网关尚未声明云端大模型访问策略（undeclared）</div>
              <p className="leading-relaxed opacity-90">
                开启后，智能问答检索到的片段将发送给当前模型{" "}
                <code className="font-mono font-semibold">{gatewayModelName || "未指定"}</code>（
                <code className="font-mono">{gatewayModelBase || "-"}</code>
                ）。如提供方后续将其收紧为仅本机模型或禁止大模型访问，本次确认将自动失效。
              </p>
            </div>
          )}

          <div className="space-y-1.5 rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-subtle)] p-3 text-[11px]">
            <div className="font-semibold text-[var(--ink-secondary)]">远端自带领域画像</div>
            {domainProfile?.domain ||
            (domainProfile?.entity_hints || []).length > 0 ||
            domainProfile?.query_tips ? (
              <div className="space-y-1 leading-relaxed text-[var(--ink-secondary)]">
                {domainProfile?.domain && (
                  <div>
                    <span className="text-[var(--ink-muted)]">领域：</span>
                    <span>{domainProfile.domain}</span>
                  </div>
                )}
                {(domainProfile?.entity_hints || []).length > 0 && (
                  <div className="flex flex-wrap items-center gap-1">
                    <span className="text-[var(--ink-muted)]">关键词：</span>
                    {(domainProfile?.entity_hints || []).map((hint) => (
                      <span
                        key={hint}
                        className="rounded bg-[var(--bg-surface)] px-1.5 py-0.5 text-[10px] text-[var(--ink-primary)] ring-1 ring-[var(--border-subtle)]"
                      >
                        {hint}
                      </span>
                    ))}
                  </div>
                )}
                {domainProfile?.query_tips && (
                  <div>
                    <span className="text-[var(--ink-muted)]">检索提示：</span>
                    <span>{domainProfile.query_tips}</span>
                  </div>
                )}
              </div>
            ) : (
              <div className="text-[var(--ink-muted)]">
                远端网关暂未返回领域画像，建议在下方填写补充描述帮助模型准确选库。
              </div>
            )}
          </div>

          <div>
            <label className="mb-1.5 flex items-center justify-between font-semibold text-[var(--ink-secondary)]">
              <span>补充领域描述（供大模型路由选库参考）</span>
              <span className="font-mono text-[11px] text-[var(--ink-muted)]">{desc.trim().length}/120</span>
            </label>
            <textarea
              rows={3}
              maxLength={120}
              value={desc}
              onChange={(e) => setDesc(e.target.value)}
              placeholder="例如：公司研发规范与接口文档，包含网关限流、发布审批与部署架构。"
              className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] px-3 py-2 text-xs text-[var(--ink-primary)] placeholder:text-[var(--ink-muted)] focus:border-[var(--accent)] focus:outline-none"
            />
            <p className="mt-1 text-[11px] text-[var(--ink-muted)]">
              保存后会与远端领域画像一并注入提问上下文（以「补充说明」形式追加），帮助模型更准确地判断选库边界。
            </p>
          </div>
        </div>

        <div className="flex items-center justify-end gap-2 px-5 py-3">
          <button
            type="button"
            autoFocus={mode === "confirm"}
            disabled={submitting}
            onClick={onClose}
            className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-3 py-1.5 text-xs font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)] disabled:opacity-50"
          >
            取消
          </button>
          <button
            type="submit"
            disabled={submitting}
            className="rounded-lg bg-[var(--accent)] px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
          >
            {submitting
              ? "处理中..."
              : mode === "confirm"
                ? "确认风险并启用"
                : "保存描述"}
          </button>
        </div>
      </form>
    </dialog>
  );
};
