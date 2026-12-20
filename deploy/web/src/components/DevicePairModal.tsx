import React, { useEffect, useId, useRef, useState } from "react";
import {
  AlertTriangle,
  Check,
  Clock,
  Loader2,
  ShieldAlert,
  Smartphone,
  Wifi,
  X,
} from "lucide-react";
import type {
  DevicePairRequest,
  DevicePairScope,
  DevicePairVaultOption,
} from "../types";
import {
  DEVICE_PAIR_SCOPES,
  computeRemainingSeconds,
  formatVerifyCode,
  validatePairSelection,
  type PairExpiryMap,
  type PairSelection,
  type PairSelectionMap,
} from "../utils/devicePairing";

interface DevicePairModalProps {
  open: boolean;
  requests: DevicePairRequest[];
  vaults: DevicePairVaultOption[];
  expiries: PairExpiryMap;
  selections: PairSelectionMap;
  initialRequestId?: string;
  busyAction: { requestId: string; action: "approve" | "reject" } | null;
  error: string;
  onChangeSelection: (requestId: string, next: PairSelection) => void;
  onApprove: (requestId: string) => void;
  onReject: (requestId: string) => void;
  onDismiss: () => void;
}

export const DevicePairModal: React.FC<DevicePairModalProps> = ({
  open,
  requests,
  vaults,
  expiries,
  selections,
  initialRequestId = "",
  busyAction,
  error,
  onChangeSelection,
  onApprove,
  onReject,
  onDismiss,
}) => {
  const dlgRef = useRef<HTMLDialogElement | null>(null);
  const titleId = useId();
  const [activeRequestId, setActiveRequestId] = useState("");
  const [nowMs, setNowMs] = useState(() => Date.now());

  const visible = Boolean(open && requests.length > 0);
  const isBusy = Boolean(busyAction);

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
    if (!visible) return;
    if (initialRequestId && requests.some((r) => r.request_id === initialRequestId)) {
      setActiveRequestId(initialRequestId);
    }
  }, [visible, initialRequestId]);

  useEffect(() => {
    if (!visible) return;
    if (!requests.some((r) => r.request_id === activeRequestId)) {
      setActiveRequestId(requests[0]?.request_id || "");
    }
  }, [visible, requests, activeRequestId]);

  useEffect(() => {
    if (!visible) return;
    setNowMs(Date.now());
    const timer = window.setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => window.clearInterval(timer);
  }, [visible]);

  // Fallback light-dismiss for browsers without <dialog closedby="any"> (e.g. Safari/WebKit)
  useEffect(() => {
    const dlg = dlgRef.current;
    if (!dlg) return;
    if (typeof HTMLDialogElement !== "undefined" && "closedBy" in HTMLDialogElement.prototype) {
      return;
    }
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
      if (pressedOutside && isOutside(e) && !isBusy) {
        onDismiss();
      }
      pressedOutside = false;
    };
    dlg.addEventListener("pointerdown", onDown);
    dlg.addEventListener("pointerup", onUp);
    return () => {
      dlg.removeEventListener("pointerdown", onDown);
      dlg.removeEventListener("pointerup", onUp);
    };
  }, [isBusy, onDismiss]);

  const active =
    requests.find((r) => r.request_id === activeRequestId) || requests[0] || null;
  const activeSel: PairSelection = active
    ? selections[active.request_id] || {
        vaults: vaults.map((v) => v.id),
        scopes:
          vaults.length > 0
            ? ["kb:context", "kb:ask", "memory:read", "memory:write"]
            : ["memory:read", "memory:write"],
      }
    : { vaults: [], scopes: [] };
  const validation = validatePairSelection(activeSel);
  const remainSec = active
    ? computeRemainingSeconds(expiries[active.request_id], active.expires_in, nowMs)
    : 0;
  const isApproving =
    active !== null &&
    busyAction?.requestId === active.request_id &&
    busyAction.action === "approve";
  const isRejecting =
    active !== null &&
    busyAction?.requestId === active.request_id &&
    busyAction.action === "reject";

  const toggleVault = (vid: string) => {
    if (!active || isBusy) return;
    const exists = activeSel.vaults.includes(vid);
    const nextVaults = exists
      ? activeSel.vaults.filter((id) => id !== vid)
      : [...activeSel.vaults, vid];
    onChangeSelection(active.request_id, { ...activeSel, vaults: nextVaults });
  };

  const toggleScope = (scopeId: DevicePairScope) => {
    if (!active || isBusy) return;
    const exists = activeSel.scopes.includes(scopeId);
    const nextScopes = exists
      ? activeSel.scopes.filter((sc) => sc !== scopeId)
      : [...activeSel.scopes, scopeId];
    onChangeSelection(active.request_id, { ...activeSel, scopes: nextScopes });
  };

  const setAllVaults = (checked: boolean) => {
    if (!active || isBusy) return;
    onChangeSelection(active.request_id, {
      ...activeSel,
      vaults: checked ? vaults.map((v) => v.id) : [],
    });
  };

  return (
    <dialog
      ref={dlgRef}
      aria-labelledby={titleId}
      {...({ closedby: isBusy ? "none" : "any" } as Record<string, string>)}
      onCancel={(e) => {
        e.preventDefault();
        if (!isBusy) onDismiss();
      }}
      onClose={() => {
        if (visible && !isBusy) onDismiss();
      }}
      className="m-auto max-h-[88vh] w-full max-w-lg flex-col overflow-hidden rounded-2xl border border-[var(--border-strong)] bg-[var(--bg-surface)] p-0 text-[var(--ink-primary)] shadow-2xl open:flex"
    >
      {active && (
        <>
          <div className="flex items-start justify-between gap-3 border-b border-[var(--border-default)] bg-[var(--bg-subtle)] px-5 py-3.5">
            <div>
              <div className="flex flex-wrap items-center gap-2">
                <Wifi className="h-4 w-4 text-[var(--accent)]" />
                <h1 id={titleId} className="text-[14px] font-bold text-[var(--ink-primary)]">
                  局域网设备请求连接
                </h1>
                {requests.length > 1 && (
                  <span className="rounded-full bg-[var(--accent-soft)] px-2 py-0.5 text-[11px] font-semibold text-[var(--accent)]">
                    {requests.length} 台待确认
                  </span>
                )}
              </div>
              <p className="mt-1 text-xs text-[var(--ink-muted)]">
                核对设备屏幕上的 6 位验证码后授权，查询与记忆仅在局域网直连完成。
              </p>
            </div>
            <button
              type="button"
              aria-label="稍后处理"
              disabled={isBusy}
              onClick={onDismiss}
              className="rounded-lg p-1 text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)] disabled:opacity-40"
            >
              <X className="h-4 w-4" />
            </button>
          </div>

          <div className="space-y-4 overflow-y-auto p-5 text-xs">
            {requests.length > 1 && (
              <div className="flex flex-wrap gap-1.5">
                {requests.map((req) => {
                  const selected = req.request_id === active.request_id;
                  return (
                    <button
                      key={req.request_id}
                      type="button"
                      disabled={isBusy}
                      onClick={() => setActiveRequestId(req.request_id)}
                      className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] font-medium transition disabled:opacity-50 ${
                        selected
                          ? "border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]"
                          : "border-[var(--border-default)] bg-[var(--bg-subtle)] text-[var(--ink-secondary)] hover:border-[var(--border-strong)]"
                      }`}
                    >
                      <Smartphone className="h-3 w-3" />
                      <span>{req.device_name || req.device_id}</span>
                      <span className="font-mono opacity-80">· {req.client_ip}</span>
                    </button>
                  );
                })}
              </div>
            )}

            {/* Verification code hero card */}
            <div className="rounded-xl border border-[var(--border-default)] bg-[var(--bg-subtle)] p-4 text-center">
              <div className="flex flex-wrap items-center justify-between gap-2 text-left text-[11px] text-[var(--ink-muted)]">
                <div className="flex min-w-0 items-center gap-1.5">
                  <Smartphone className="h-3.5 w-3.5 shrink-0 text-[var(--ink-secondary)]" />
                  <span className="truncate font-semibold text-[var(--ink-primary)]">
                    {active.device_name || active.device_id}
                  </span>
                  <span className="truncate font-mono">({active.client_ip})</span>
                </div>
                <span
                  className={`inline-flex shrink-0 items-center gap-1 rounded-md px-1.5 py-0.5 font-mono tabular-nums ${
                    remainSec <= 20
                      ? "bg-amber-100 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300"
                      : "bg-[var(--bg-muted)] text-[var(--ink-secondary)]"
                  }`}
                >
                  <Clock className="h-3 w-3" />
                  {remainSec}s 后过期
                </span>
              </div>

              <div className="mt-3 font-mono text-3xl font-bold tracking-[0.22em] text-[var(--accent)] tabular-nums">
                {formatVerifyCode(active.verify_code)}
              </div>
              <div className="mt-2 text-[11px] text-[var(--ink-muted)]">
                请核对设备屏幕显示的 6 位验证码是否一致
              </div>
              <div className="mt-1 truncate font-mono text-[10px] text-[var(--ink-muted)] opacity-80">
                设备 ID：{active.device_id}
              </div>
            </div>

            {/* Vault authorization */}
            <section className="space-y-2">
              <div className="flex items-center justify-between gap-2">
                <h2 className="text-xs font-semibold text-[var(--ink-primary)]">
                  授权知识库
                  <span className="ml-1.5 font-normal text-[var(--ink-muted)]">
                    已选 {activeSel.vaults.length} / {vaults.length}
                  </span>
                </h2>
                {vaults.length > 1 && (
                  <div className="flex items-center gap-2 text-[11px]">
                    <button
                      type="button"
                      disabled={isBusy}
                      onClick={() => setAllVaults(true)}
                      className="font-medium text-[var(--accent)] hover:underline disabled:opacity-40"
                    >
                      全选
                    </button>
                    <button
                      type="button"
                      disabled={isBusy}
                      onClick={() => setAllVaults(false)}
                      className="font-medium text-[var(--ink-muted)] hover:text-[var(--ink-primary)] hover:underline disabled:opacity-40"
                    >
                      清空
                    </button>
                  </div>
                )}
              </div>

              {vaults.length === 0 ? (
                <div className="flex items-start gap-2 rounded-xl border border-amber-300 bg-amber-50 px-3 py-2.5 text-[11px] text-amber-900 dark:border-amber-700/80 dark:bg-amber-950/35 dark:text-amber-300">
                  <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                  <span>当前无已就绪本地库，可先仅勾选「本地记忆」完成配对。</span>
                </div>
              ) : (
                <div className="max-h-40 space-y-1.5 overflow-y-auto pr-0.5">
                  {vaults.map((v) => {
                    const checked = activeSel.vaults.includes(v.id);
                    return (
                      <label
                        key={v.id}
                        className={`flex cursor-pointer items-center justify-between gap-2 rounded-lg border px-3 py-2 transition ${
                          checked
                            ? "border-[var(--accent)]/50 bg-[var(--accent-soft)]/50"
                            : "border-[var(--border-default)] bg-[var(--bg-subtle)] hover:border-[var(--border-strong)]"
                        }`}
                      >
                        <div className="flex min-w-0 items-center gap-2">
                          <input
                            type="checkbox"
                            disabled={isBusy}
                            checked={checked}
                            onChange={() => toggleVault(v.id)}
                          />
                          <span className="truncate font-medium text-[var(--ink-primary)]">
                            {v.name || v.id}
                          </span>
                          <span className="truncate font-mono text-[10px] text-[var(--ink-muted)]">
                            {v.id}
                          </span>
                        </div>
                        {v.sensitive && (
                          <span className="inline-flex shrink-0 items-center gap-1 rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-medium text-amber-800 dark:bg-amber-950/60 dark:text-amber-300">
                            <ShieldAlert className="h-3 w-3" />
                            敏感 · 本地模型
                          </span>
                        )}
                      </label>
                    );
                  })}
                </div>
              )}
            </section>

            {/* Scopes authorization */}
            <section className="space-y-2">
              <h2 className="text-xs font-semibold text-[var(--ink-primary)]">授权能力</h2>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                {DEVICE_PAIR_SCOPES.map((sc) => {
                  const checked = activeSel.scopes.includes(sc.id);
                  return (
                    <label
                      key={sc.id}
                      className={`flex cursor-pointer items-start gap-2 rounded-lg border px-3 py-2 transition ${
                        checked
                          ? "border-[var(--accent)]/50 bg-[var(--accent-soft)]/50"
                          : "border-[var(--border-default)] bg-[var(--bg-subtle)] hover:border-[var(--border-strong)]"
                      }`}
                    >
                      <input
                        type="checkbox"
                        disabled={isBusy}
                        checked={checked}
                        onChange={() => toggleScope(sc.id)}
                        className="mt-0.5"
                      />
                      <div className="min-w-0">
                        <div className="font-medium text-[var(--ink-primary)]">{sc.label}</div>
                        <div className="text-[11px] text-[var(--ink-muted)]">{sc.desc}</div>
                      </div>
                    </label>
                  );
                })}
              </div>
            </section>

            {(error || !validation.valid) && (
              <div className="flex items-start gap-2 rounded-xl border border-rose-300 bg-rose-50 px-3.5 py-2.5 text-rose-800 dark:border-rose-700 dark:bg-rose-950/40 dark:text-rose-300">
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                <div className="min-w-0 break-words">{error || validation.error}</div>
              </div>
            )}
          </div>

          <div className="flex items-center justify-between gap-2 border-t border-[var(--border-default)] bg-[var(--bg-subtle)] px-5 py-3 text-xs">
            <button
              type="button"
              disabled={isBusy}
              onClick={() => onReject(active.request_id)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-rose-300 bg-rose-50 px-3 py-1.5 font-medium text-rose-700 hover:bg-rose-100 disabled:opacity-40 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300 dark:hover:bg-rose-950/70"
            >
              {isRejecting && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
              {isRejecting ? "正在拒绝..." : "拒绝"}
            </button>
            <div className="flex items-center gap-2">
              <button
                type="button"
                autoFocus
                disabled={isBusy}
                onClick={onDismiss}
                className="rounded-lg border border-[var(--border-default)] bg-[var(--bg-surface)] px-3.5 py-1.5 font-medium text-[var(--ink-secondary)] hover:bg-[var(--bg-muted)] disabled:opacity-40"
              >
                稍后处理
              </button>
              <button
                type="button"
                disabled={isBusy || !validation.valid}
                onClick={() => onApprove(active.request_id)}
                className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-4 py-1.5 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-45"
              >
                {isApproving ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <Check className="h-3.5 w-3.5" />
                )}
                {isApproving ? "正在授权..." : "允许连接"}
              </button>
            </div>
          </div>
        </>
      )}
    </dialog>
  );
};
