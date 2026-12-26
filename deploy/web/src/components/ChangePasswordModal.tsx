import React, { useEffect, useId, useState } from "react";
import { Check, Eye, EyeOff, KeyRound, Loader2, X } from "lucide-react";
import { api } from "../api/client";

interface ChangePasswordModalProps {
  open: boolean;
  username: string;
  onClose: () => void;
  onToast: (kind: "success" | "error" | "info", msg: string) => void;
}

export const ChangePasswordModal: React.FC<ChangePasswordModalProps> = ({
  open,
  username,
  onClose,
  onToast,
}) => {
  const titleId = useId();
  const helpId = useId();
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [showCurrent, setShowCurrent] = useState(false);
  const [showNew, setShowNew] = useState(false);
  const [showConfirm, setShowConfirm] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!open) return;
    setCurrentPassword("");
    setNewPassword("");
    setConfirmPassword("");
    setShowCurrent(false);
    setShowNew(false);
    setShowConfirm(false);
    setError("");
    setSaving(false);
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape" && !saving) onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, saving, onClose]);

  if (!open) return null;

  const handleSubmit = async (ev: React.FormEvent) => {
    ev.preventDefault();
    if (saving) return;
    if (!currentPassword) {
      setError("请输入当前密码");
      return;
    }
    if (newPassword.length < 6) {
      setError("新密码长度至少为 6 位");
      return;
    }
    if (newPassword === "1234") {
      setError("新密码不能与初始密码 1234 相同");
      return;
    }
    if (newPassword === currentPassword) {
      setError("新密码不能与当前密码相同");
      return;
    }
    if (newPassword !== confirmPassword) {
      setError("两次输入的新密码不一致");
      return;
    }

    setError("");
    setSaving(true);
    try {
      await api.changeAdminPassword({
        current_password: currentPassword,
        new_password: newPassword,
        confirm_password: confirmPassword,
      });
      onToast("success", "管理员密码已更新，其他设备登录状态已自动失效");
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/45 p-4 backdrop-blur-[2px]"
      onMouseDown={(ev) => {
        if (ev.target === ev.currentTarget && !saving) onClose();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        className="w-full max-w-md overflow-hidden rounded-2xl border border-[var(--border-default)] bg-[var(--bg-surface)] shadow-2xl"
      >
        {/* Header */}
        <div className="flex items-center justify-between border-b border-[var(--border-default)] px-5 py-3.5">
          <div className="flex items-center gap-2">
            <span className="inline-flex h-7 w-7 items-center justify-center rounded-lg bg-[var(--accent-soft)] text-[var(--accent)]">
              <KeyRound className="h-4 w-4" />
            </span>
            <h2 id={titleId} className="text-[15px] font-bold text-[var(--ink-primary)]">
              修改管理员密码
            </h2>
          </div>
          <button
            type="button"
            disabled={saving}
            onClick={onClose}
            aria-label="关闭窗口"
            className="inline-flex h-7 w-7 items-center justify-center rounded-lg text-[var(--ink-muted)] hover:bg-[var(--bg-muted)] hover:text-[var(--ink-primary)] disabled:opacity-50"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Form */}
        <form onSubmit={(ev) => void handleSubmit(ev)} className="flex flex-col">
          <div className="space-y-3.5 p-5 text-xs">
            {error && (
              <div
                role="alert"
                aria-live="polite"
                className="rounded-lg border border-rose-300 bg-rose-50 px-3 py-2 text-rose-700 dark:border-rose-800 dark:bg-rose-950/40 dark:text-rose-300"
              >
                {error}
              </div>
            )}

            <div>
              <label
                htmlFor="modal-auth-user"
                className="mb-1 block font-semibold text-[var(--ink-secondary)]"
              >
                用户名
              </label>
              <input
                id="modal-auth-user"
                name="username"
                type="text"
                readOnly
                value={username || "root"}
                autoComplete="username"
                className="w-full rounded-lg border border-[var(--border-default)] bg-[var(--bg-subtle)] px-3 py-2 text-[var(--ink-secondary)]"
              />
            </div>

            <div>
              <label
                htmlFor="modal-current-password"
                className="mb-1 block font-semibold text-[var(--ink-secondary)]"
              >
                当前密码
              </label>
              <div className="relative">
                <input
                  id="modal-current-password"
                  name="current_password"
                  type={showCurrent ? "text" : "password"}
                  autoComplete="current-password"
                  required
                  autoFocus
                  value={currentPassword}
                  onChange={(e) => {
                    setCurrentPassword(e.target.value);
                    if (error) setError("");
                  }}
                  placeholder="请输入当前密码"
                  className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-2 pr-9 text-[var(--ink-primary)] outline-none focus:border-[var(--accent)]"
                />
                <button
                  type="button"
                  aria-pressed={showCurrent}
                  aria-label={showCurrent ? "隐藏当前密码" : "显示当前密码"}
                  onClick={() => setShowCurrent((v) => !v)}
                  className="absolute right-1.5 top-1/2 -translate-y-1/2 rounded p-1 text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
                >
                  {showCurrent ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                </button>
              </div>
            </div>

            <div>
              <label
                htmlFor="modal-new-password"
                className="mb-1 block font-semibold text-[var(--ink-secondary)]"
              >
                新密码
              </label>
              <div className="relative">
                <input
                  id="modal-new-password"
                  name="new_password"
                  type={showNew ? "text" : "password"}
                  autoComplete="new-password"
                  minLength={6}
                  maxLength={128}
                  required
                  aria-describedby={helpId}
                  value={newPassword}
                  onChange={(e) => {
                    setNewPassword(e.target.value);
                    if (error) setError("");
                  }}
                  placeholder="请输入至少 6 位新密码"
                  className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-2 pr-9 text-[var(--ink-primary)] outline-none focus:border-[var(--accent)]"
                />
                <button
                  type="button"
                  aria-pressed={showNew}
                  aria-label={showNew ? "隐藏新密码" : "显示新密码"}
                  onClick={() => setShowNew((v) => !v)}
                  className="absolute right-1.5 top-1/2 -translate-y-1/2 rounded p-1 text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
                >
                  {showNew ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                </button>
              </div>
              <p id={helpId} className="mt-1 text-[11px] text-[var(--ink-muted)]">
                至少 6 位，不能与初始密码 1234 或当前密码相同。
              </p>
            </div>

            <div>
              <label
                htmlFor="modal-confirm-password"
                className="mb-1 block font-semibold text-[var(--ink-secondary)]"
              >
                确认新密码
              </label>
              <div className="relative">
                <input
                  id="modal-confirm-password"
                  name="confirm_password"
                  type={showConfirm ? "text" : "password"}
                  autoComplete="new-password"
                  minLength={6}
                  maxLength={128}
                  required
                  value={confirmPassword}
                  onChange={(e) => {
                    setConfirmPassword(e.target.value);
                    if (error) setError("");
                  }}
                  placeholder="请再次输入新密码"
                  className="w-full rounded-lg border border-[var(--border-strong)] bg-[var(--bg-surface)] px-3 py-2 pr-9 text-[var(--ink-primary)] outline-none focus:border-[var(--accent)]"
                />
                <button
                  type="button"
                  aria-pressed={showConfirm}
                  aria-label={showConfirm ? "隐藏确认密码" : "显示确认密码"}
                  onClick={() => setShowConfirm((v) => !v)}
                  className="absolute right-1.5 top-1/2 -translate-y-1/2 rounded p-1 text-[var(--ink-muted)] hover:text-[var(--ink-primary)]"
                >
                  {showConfirm ? (
                    <EyeOff className="h-3.5 w-3.5" />
                  ) : (
                    <Eye className="h-3.5 w-3.5" />
                  )}
                </button>
              </div>
            </div>
          </div>

          {/* Footer */}
          <div className="flex items-center justify-end gap-2 border-t border-[var(--border-default)] bg-[var(--bg-subtle)] px-5 py-3 text-xs">
            <button
              type="button"
              disabled={saving}
              onClick={onClose}
              className="rounded-lg px-3 py-1.5 font-medium text-[var(--ink-muted)] hover:text-[var(--ink-primary)] disabled:opacity-50"
            >
              取消
            </button>
            <button
              type="submit"
              disabled={saving}
              className="inline-flex items-center gap-1.5 rounded-lg bg-[var(--accent)] px-4 py-1.5 font-semibold text-white hover:bg-[var(--accent-hover)] disabled:opacity-50"
            >
              {saving ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Check className="h-3.5 w-3.5" />
              )}
              保存新密码
            </button>
          </div>
        </form>
      </div>
    </div>
  );
};
