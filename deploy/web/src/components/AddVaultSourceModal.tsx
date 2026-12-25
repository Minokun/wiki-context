import React, { useEffect, useId, useMemo, useRef } from "react";
import {
  BookOpen,
  ChevronRight,
  CloudDownload,
  FolderOpen,
  GitBranch,
  HardDrive,
  MessagesSquare,
  Plus,
  X,
} from "lucide-react";
import type {
  DingTalkStatusResponse,
  FeishuStatusResponse,
  ImaStatusResponse,
  NasStatusResponse,
  SvnStatusResponse,
} from "../types";
import {
  buildVaultSourceOptions,
  type VaultSourceId,
  type VaultSourceOption,
} from "../utils/vaultSources";

interface AddVaultSourceModalProps {
  open: boolean;
  imaStatus: ImaStatusResponse | null;
  dingtalkStatus: DingTalkStatusResponse | null;
  nasStatus?: NasStatusResponse | null;
  svnStatus?: SvnStatusResponse | null;
  feishuStatus?: FeishuStatusResponse | null;
  onClose: () => void;
  onSelectSource: (sourceId: VaultSourceId) => void;
}

const SOURCE_VISUALS: Record<
  VaultSourceId,
  { icon: React.ComponentType<{ className?: string }>; boxCls: string }
> = {
  local: {
    icon: FolderOpen,
    boxCls: "bg-[var(--accent-soft)] text-[var(--accent)]",
  },
  ima: {
    icon: CloudDownload,
    boxCls: "bg-sky-500/12 text-sky-600 dark:bg-sky-500/20 dark:text-sky-300",
  },
  dingtalk: {
    icon: MessagesSquare,
    boxCls: "bg-cyan-500/12 text-cyan-600 dark:bg-cyan-500/20 dark:text-cyan-300",
  },
  nas: {
    icon: HardDrive,
    boxCls: "bg-slate-500/12 text-slate-600 dark:bg-slate-500/20 dark:text-slate-300",
  },
  svn: {
    icon: GitBranch,
    boxCls: "bg-amber-500/12 text-amber-600 dark:bg-amber-500/20 dark:text-amber-300",
  },
  feishu: {
    icon: BookOpen,
    boxCls: "bg-indigo-500/12 text-indigo-600 dark:bg-indigo-500/20 dark:text-indigo-300",
  },
};

function renderStatusBadge(option: VaultSourceOption) {
  if (!option.badgeLabel) return null;
  if (option.badgeTone === "connected") {
    return (
      <span className="inline-flex shrink-0 items-center gap-1 rounded-full bg-emerald-500/12 px-2 py-0.5 text-[11px] font-semibold text-emerald-700 dark:bg-emerald-500/20 dark:text-emerald-300">
        <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" aria-hidden="true" />
        {option.badgeLabel}
      </span>
    );
  }
  if (option.badgeTone === "attention") {
    return (
      <span className="inline-flex shrink-0 items-center gap-1 rounded-full bg-amber-500/15 px-2 py-0.5 text-[11px] font-semibold text-amber-800 dark:bg-amber-500/25 dark:text-amber-300">
        <span className="h-1.5 w-1.5 rounded-full bg-amber-500" aria-hidden="true" />
        {option.badgeLabel}
      </span>
    );
  }
  return (
    <span className="inline-flex shrink-0 items-center rounded-full bg-[var(--bg-muted)] px-2 py-0.5 text-[11px] font-medium text-[var(--ink-muted)]">
      {option.badgeLabel}
    </span>
  );
}

export const AddVaultSourceModal: React.FC<AddVaultSourceModalProps> = ({
  open,
  imaStatus,
  dingtalkStatus,
  nasStatus = null,
  svnStatus = null,
  feishuStatus = null,
  onClose,
  onSelectSource,
}) => {
  const dlgRef = useRef<HTMLDialogElement | null>(null);
  const titleId = useId();

  const options = useMemo(
    () => buildVaultSourceOptions({ imaStatus, dingtalkStatus, nasStatus, svnStatus, feishuStatus }),
    [imaStatus, dingtalkStatus, nasStatus, svnStatus, feishuStatus],
  );

  useEffect(() => {
    const dlg = dlgRef.current;
    if (!dlg) return;
    if (open) {
      if (!dlg.open) dlg.showModal();
    } else if (dlg.open) {
      dlg.close();
    }
  }, [open]);

  // Light-dismiss fallback for browsers without native <dialog closedby="any"> (e.g. Safari / WKWebView).
  useEffect(() => {
    const dlg = dlgRef.current;
    if (!dlg || "closedBy" in HTMLDialogElement.prototype) return;

    const isOutside = (e: PointerEvent) => {
      const r = dlg.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };

    let pressedOutside = false;
    const onPointerDown = (e: PointerEvent) => {
      pressedOutside = isOutside(e);
    };
    const onPointerUp = (e: PointerEvent) => {
      if (pressedOutside && isOutside(e) && dlg.open) {
        dlg.close();
      }
      pressedOutside = false;
    };

    dlg.addEventListener("pointerdown", onPointerDown);
    dlg.addEventListener("pointerup", onPointerUp);
    return () => {
      dlg.removeEventListener("pointerdown", onPointerDown);
      dlg.removeEventListener("pointerup", onPointerUp);
    };
  }, []);

  return (
    <dialog
      ref={dlgRef}
      aria-labelledby={titleId}
      {...({ closedby: "any" } as Record<string, string>)}
      onClose={() => {
        if (open) onClose();
      }}
      className="m-auto w-[min(94vw,640px)] rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-0 text-[var(--ink-primary)] shadow-2xl"
    >
      <div className="flex flex-col">
        <div className="flex items-start justify-between gap-3 border-b border-[var(--border-subtle)] px-5 py-4">
          <div className="flex items-start gap-2.5">
            <span className="mt-0.5 inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-[var(--accent-soft)] text-[var(--accent)]">
              <Plus className="h-4 w-4" />
            </span>
            <div>
              <h1 id={titleId} className="text-[15px] font-bold text-[var(--ink-primary)]">
                添加知识库
              </h1>
              <p className="mt-0.5 text-xs text-[var(--ink-muted)]">
                选择知识库来源，新增本地目录、新服务器/仓库账号或接入更多知识库；已接入来源可直接在主界面点击配置
              </p>
            </div>
          </div>
          <button
            type="button"
            aria-label="关闭"
            onClick={onClose}
            className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)]"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="p-5">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            {options.map((opt) => {
              const visual = SOURCE_VISUALS[opt.id];
              const Icon = visual.icon;
              if (!opt.available) {
                return (
                  <button
                    key={opt.id}
                    type="button"
                    disabled
                    className="flex cursor-not-allowed items-start gap-3 rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-3.5 text-left opacity-65"
                  >
                    <span
                      className={`inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-lg ${visual.boxCls}`}
                    >
                      <Icon className="h-4 w-4" />
                    </span>
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center justify-between gap-1.5">
                        <span className="text-[13px] font-bold text-[var(--ink-primary)]">
                          {opt.name}
                        </span>
                        {renderStatusBadge(opt)}
                      </div>
                      <p className="mt-1 text-xs leading-relaxed text-[var(--ink-muted)]">
                        {opt.description}
                      </p>
                    </div>
                  </button>
                );
              }

              return (
                <button
                  key={opt.id}
                  type="button"
                  autoFocus={opt.id === "local"}
                  onClick={() => onSelectSource(opt.id)}
                  className="group flex items-start gap-3 rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)] p-3.5 text-left transition-colors hover:border-[var(--accent)] hover:bg-[var(--accent-soft)]/35 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent)]"
                >
                  <span
                    className={`inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-lg ${visual.boxCls}`}
                  >
                    <Icon className="h-4 w-4" />
                  </span>
                  <div className="min-w-0 flex-1">
                    <div className="flex items-start justify-between gap-1.5">
                      <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                        <span className="text-[13px] font-bold text-[var(--ink-primary)] group-hover:text-[var(--accent)]">
                          {opt.name}
                        </span>
                        {renderStatusBadge(opt)}
                      </div>
                      <ChevronRight className="mt-0.5 h-4 w-4 shrink-0 text-[var(--ink-muted)] transition-transform group-hover:translate-x-0.5 group-hover:text-[var(--accent)]" />
                    </div>
                    <p className="mt-1 text-xs leading-relaxed text-[var(--ink-secondary)]">
                      {opt.description}
                    </p>
                    {opt.hint && (
                      <p
                        className={`mt-1 truncate text-[11px] font-medium ${
                          opt.badgeTone === "attention"
                            ? "text-amber-700 dark:text-amber-300"
                            : "text-emerald-700 dark:text-emerald-300"
                        }`}
                      >
                        {opt.hint}
                      </p>
                    )}
                  </div>
                </button>
              );
            })}
          </div>
        </div>

        <div className="border-t border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-5 py-2.5 text-xs text-[var(--ink-muted)]">
          提示：也可以直接将本地文件夹拖入窗口快速添加
        </div>
      </div>
    </dialog>
  );
};
