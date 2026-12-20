import React, { useEffect, useId, useRef, useState } from "react";
import { AlertTriangle, ArrowUpCircle, Check, CheckCircle2, Copy, Download, Loader2, X } from "lucide-react";
import { copyToClipboard, type AppUpdateInfo, type UpdateProgress } from "../platform/adapter";

interface UpdateModalProps {
  open: boolean;
  updateInfo: AppUpdateInfo | null;
  installing: boolean;
  progress: UpdateProgress | null;
  error: string;
  onInstall: () => void;
  onSnooze: () => void;
  onSkipVersion: () => void;
}

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export const UpdateModal: React.FC<UpdateModalProps> = ({
  open,
  updateInfo,
  installing,
  progress,
  error,
  onInstall,
  onSnooze,
  onSkipVersion,
}) => {
  const dlgRef = useRef<HTMLDialogElement | null>(null);
  const titleId = useId();
  const [copiedCmd, setCopiedCmd] = useState(false);
  const visible = Boolean(open && updateInfo);
  const autoInstallDisabled = updateInfo?.canAutoInstall === false;
  const restartRequiredDone = progress?.phase === "restart_required";

  useEffect(() => {
    const dlg = dlgRef.current;
    if (!dlg) return;
    if (visible) {
      if (!dlg.open) dlg.showModal();
    } else if (dlg.open) {
      dlg.close();
    }
  }, [visible]);

  useEffect(() => {
    const dlg = dlgRef.current;
    if (!dlg) return;
    let pressedOutside = false;
    const isOutside = (e: PointerEvent) => {
      const r = dlg.getBoundingClientRect();
      return (
        e.clientX < r.left ||
        e.clientX > r.right ||
        e.clientY < r.top ||
        e.clientY > r.bottom
      );
    };
    const onDown = (e: PointerEvent) => {
      pressedOutside = isOutside(e);
    };
    const onUp = (e: PointerEvent) => {
      if (pressedOutside && isOutside(e) && !installing) {
        onSnooze();
      }
      pressedOutside = false;
    };
    dlg.addEventListener("pointerdown", onDown);
    dlg.addEventListener("pointerup", onUp);
    return () => {
      dlg.removeEventListener("pointerdown", onDown);
      dlg.removeEventListener("pointerup", onUp);
    };
  }, [installing, onSnooze]);

  const pct = progress?.percent;

  return (
    <dialog
      ref={dlgRef}
      aria-labelledby={titleId}
      onCancel={(e) => {
        e.preventDefault();
        if (!installing) onSnooze();
      }}
      className="m-auto max-h-[85vh] w-full max-w-lg flex-col overflow-hidden rounded-2xl border border-[var(--border-strong)] bg-[var(--bg-surface)] p-0 text-[var(--ink-primary)] shadow-2xl backdrop:bg-black/45 backdrop:backdrop-blur-xs open:flex"
    >
      {updateInfo && (
        <>
          <div className="flex items-start justify-between gap-3 border-b border-[var(--border-default)] bg-[var(--bg-subtle)] px-5 py-3.5">
            <div>
              <div className="flex items-center gap-2">
                <ArrowUpCircle className="h-4 w-4 text-[var(--accent)]" />
                <h1 id={titleId} className="text-[14px] font-bold text-[var(--ink-primary)]">
                  发现新版本 v{updateInfo.version}
                </h1>
              </div>
              <p className="mt-1 font-mono text-xs text-[var(--ink-muted)]">
                当前 v{updateInfo.currentVersion} → 新版 v{updateInfo.version}
              </p>
            </div>
            {!installing && (
              <button
                type="button"
                aria-label="关闭更新提示"
                onClick={onSnooze}
                className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
              >
                <X className="h-4 w-4" />
              </button>
            )}
          </div>

          <div className="space-y-4 overflow-y-auto p-5 text-xs">
            {updateInfo.body && (
              <div className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-3.5">
                <div className="mb-1.5 font-semibold text-[var(--ink-secondary)]">更新内容</div>
                <pre className="max-h-48 overflow-y-auto whitespace-pre-wrap font-sans leading-relaxed text-[var(--ink-secondary)]">
                  {updateInfo.body}
                </pre>
              </div>
            )}

            {installing && progress && progress.phase !== "restart_required" && (
              <div className="space-y-2 rounded-xl border border-[var(--accent)]/30 bg-[var(--accent-soft)]/50 p-3.5">
                <div className="flex items-center justify-between font-medium text-[var(--ink-primary)]">
                  <span className="inline-flex items-center gap-1.5">
                    <Loader2 className="h-3.5 w-3.5 animate-spin text-[var(--accent)]" />
                    {progress.phase === "restarting"
                      ? progress.message || "正在重启服务，完成后将自动刷新页面..."
                      : progress.phase === "installing"
                        ? updateInfo.isWeb
                          ? progress.message || "正在安装新版本并准备重启服务..."
                          : "正在校验签名并安装重启..."
                        : pct !== undefined
                          ? `正在下载更新 ${pct}%`
                          : progress.message || "正在下载更新..."}
                  </span>
                  {progress.downloaded > 0 && progress.phase === "downloading" && (
                    <span className="font-mono text-[11px] text-[var(--ink-muted)]">
                      {formatBytes(progress.downloaded)}
                      {progress.total ? ` / ${formatBytes(progress.total)}` : ""}
                    </span>
                  )}
                </div>
                <div className="h-2 w-full overflow-hidden rounded-full bg-[var(--bg-muted)]">
                  <div
                    className="h-full rounded-full bg-[var(--accent)] transition-all duration-200"
                    style={{ width: `${pct !== undefined ? Math.max(4, pct) : 65}%` }}
                  />
                </div>
              </div>
            )}

            {restartRequiredDone && progress && (
              <div className="flex items-start gap-2 rounded-xl border border-emerald-300 bg-emerald-50 px-3.5 py-2.5 text-emerald-800 dark:border-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-300">
                <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0" />
                <div className="min-w-0 leading-relaxed">
                  {progress.message || "新版本已安装完成，请手动重启服务使新版本生效。"}
                </div>
              </div>
            )}

            {autoInstallDisabled && (
              <div className="space-y-2.5 rounded-xl border border-amber-300 bg-amber-50 px-3.5 py-3 text-amber-900 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-200">
                <div className="flex items-start gap-2">
                  <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                  <div className="min-w-0 leading-relaxed">
                    {updateInfo.reason || "当前运行环境不支持页面内一键自动更新，请使用下方命令手动更新。"}
                  </div>
                </div>
                {updateInfo.manualCommand && (
                  <div className="flex items-center gap-2 rounded-lg border border-amber-300/70 bg-white/80 px-2.5 py-2 font-mono text-[11px] text-[var(--ink-primary)] dark:border-amber-700/70 dark:bg-black/30">
                    <code className="min-w-0 flex-1 overflow-x-auto whitespace-nowrap">
                      {updateInfo.manualCommand}
                    </code>
                    <button
                      type="button"
                      onClick={async () => {
                        const ok = await copyToClipboard(updateInfo.manualCommand || "");
                        if (ok) {
                          setCopiedCmd(true);
                          setTimeout(() => setCopiedCmd(false), 1800);
                        }
                      }}
                      className="inline-flex shrink-0 items-center gap-1 rounded border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-1 text-[11px] font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
                    >
                      {copiedCmd ? <Check className="h-3 w-3 text-emerald-600" /> : <Copy className="h-3 w-3" />}
                      {copiedCmd ? "已复制" : "复制"}
                    </button>
                  </div>
                )}
              </div>
            )}

            {error && (
              <div className="flex items-start gap-2 rounded-xl border border-rose-300 bg-rose-50 px-3.5 py-2.5 text-rose-800 dark:border-rose-700 dark:bg-rose-950/40 dark:text-rose-300">
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                <div className="min-w-0 break-all">{error}</div>
              </div>
            )}
          </div>

          <div className="flex items-center justify-between gap-2 border-t border-[var(--border-default)] bg-[var(--bg-subtle)] px-5 py-3 text-xs">
            <button
              type="button"
              disabled={installing}
              onClick={onSkipVersion}
              className="rounded-lg px-2.5 py-1.5 text-[11px] font-medium text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)] disabled:opacity-40"
            >
              跳过此版本
            </button>
            <div className="flex items-center gap-2">
              <button
                type="button"
                autoFocus
                disabled={installing}
                onClick={onSnooze}
                className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-3.5 py-1.5 font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] disabled:opacity-40"
              >
                稍后提醒
              </button>
              {!autoInstallDisabled && !restartRequiredDone && (
                <button
                  type="button"
                  disabled={installing}
                  onClick={onInstall}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-4 py-1.5 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
                >
                  <Download className="h-3.5 w-3.5" />
                  {installing ? "正在更新..." : error ? "重试更新" : "立即更新并重启"}
                </button>
              )}
            </div>
          </div>
        </>
      )}
    </dialog>
  );
};
