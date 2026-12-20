export const UPDATE_CHECK_INITIAL_DELAY_MS = 5_000;
export const UPDATE_CHECK_INTERVAL_MS = 4 * 60 * 60 * 1000;
export const UPDATE_SNOOZE_MS = 24 * 60 * 60 * 1000;
export const UPDATE_MAX_SNOOZE_MS = 7 * 24 * 60 * 60 * 1000;
export const UPDATE_PROMPT_STORAGE_KEY = "wctx.update.promptState.v1";

export interface UpdatePromptState {
  snoozedVersion?: string;
  snoozedUntil?: number;
  skippedVersion?: string;
  lastCheckedAt?: number;
}

export type AutoPromptSkipReason =
  | "ok"
  | "not_newer"
  | "session_dismissed"
  | "skipped_version"
  | "snoozed"
  | "active_overlay";

function normalizeVersionStr(raw: unknown): string | undefined {
  if (typeof raw !== "string") return undefined;
  const trimmed = raw.trim().replace(/^v/i, "");
  return trimmed || undefined;
}

/** Compare numeric dot-separated semver strings (e.g. `0.7.3` vs `v0.7.2`). */
export function compareSemver(a: string, b: string): number {
  const pa = (normalizeVersionStr(a) || "0").split(".").map((s) => Number.parseInt(s, 10) || 0);
  const pb = (normalizeVersionStr(b) || "0").split(".").map((s) => Number.parseInt(s, 10) || 0);
  const len = Math.max(pa.length, pb.length);
  for (let i = 0; i < len; i += 1) {
    const va = pa[i] ?? 0;
    const vb = pb[i] ?? 0;
    if (va > vb) return 1;
    if (va < vb) return -1;
  }
  return 0;
}

/** Validate and clamp persisted prompt-suppression state, purging stale version markers after upgrade. */
export function normalizeUpdatePromptState(
  raw: unknown,
  currentVersion: string | undefined,
  nowMs: number,
): UpdatePromptState {
  if (!raw || typeof raw !== "object") return {};
  const obj = raw as Record<string, unknown>;
  const out: UpdatePromptState = {};
  const curVer = normalizeVersionStr(currentVersion);

  if (typeof obj.lastCheckedAt === "number" && Number.isFinite(obj.lastCheckedAt) && obj.lastCheckedAt > 0) {
    out.lastCheckedAt = Math.min(obj.lastCheckedAt, nowMs);
  }

  const skipped = normalizeVersionStr(obj.skippedVersion);
  if (skipped && (!curVer || compareSemver(skipped, curVer) > 0)) {
    out.skippedVersion = skipped;
  }

  const snoozedVer = normalizeVersionStr(obj.snoozedVersion);
  const rawUntil = obj.snoozedUntil;
  if (
    snoozedVer &&
    typeof rawUntil === "number" &&
    Number.isFinite(rawUntil) &&
    rawUntil > nowMs &&
    (!curVer || compareSemver(snoozedVer, curVer) > 0)
  ) {
    out.snoozedVersion = snoozedVer;
    out.snoozedUntil = Math.min(rawUntil, nowMs + UPDATE_MAX_SNOOZE_MS);
  }

  return out;
}

export function loadUpdatePromptState(currentVersion?: string, nowMs = Date.now()): UpdatePromptState {
  try {
    if (typeof window === "undefined" || !window.localStorage) return {};
    const raw = window.localStorage.getItem(UPDATE_PROMPT_STORAGE_KEY);
    if (!raw) return {};
    return normalizeUpdatePromptState(JSON.parse(raw), currentVersion, nowMs);
  } catch {
    return {};
  }
}

export function saveUpdatePromptState(state: UpdatePromptState): void {
  try {
    if (typeof window === "undefined" || !window.localStorage) return;
    window.localStorage.setItem(UPDATE_PROMPT_STORAGE_KEY, JSON.stringify(state));
  } catch {
    // ignore storage quota/privacy mode failures
  }
}

export function shouldRunScheduledCheck(
  nowMs: number,
  lastCheckedAt?: number,
  intervalMs = UPDATE_CHECK_INTERVAL_MS,
): boolean {
  if (typeof lastCheckedAt !== "number" || !Number.isFinite(lastCheckedAt) || lastCheckedAt <= 0) {
    return true;
  }
  return nowMs - lastCheckedAt >= intervalMs;
}

export function shouldAutoPromptUpdate(params: {
  version: string;
  currentVersion?: string;
  nowMs: number;
  state: UpdatePromptState;
  sessionDismissedVersion?: string | null;
  hasActiveOverlay?: boolean;
}): { prompt: boolean; reason: AutoPromptSkipReason } {
  const targetVer = normalizeVersionStr(params.version);
  if (!targetVer) return { prompt: false, reason: "not_newer" };

  const curVer = normalizeVersionStr(params.currentVersion);
  if (curVer && compareSemver(targetVer, curVer) <= 0) {
    return { prompt: false, reason: "not_newer" };
  }

  const sessVer = normalizeVersionStr(params.sessionDismissedVersion ?? undefined);
  if (sessVer && compareSemver(targetVer, sessVer) <= 0) {
    return { prompt: false, reason: "session_dismissed" };
  }

  const skipped = normalizeVersionStr(params.state.skippedVersion);
  if (skipped && compareSemver(targetVer, skipped) <= 0) {
    return { prompt: false, reason: "skipped_version" };
  }

  const snoozedVer = normalizeVersionStr(params.state.snoozedVersion);
  if (
    snoozedVer &&
    typeof params.state.snoozedUntil === "number" &&
    params.state.snoozedUntil > params.nowMs &&
    compareSemver(targetVer, snoozedVer) <= 0
  ) {
    return { prompt: false, reason: "snoozed" };
  }

  if (params.hasActiveOverlay) {
    return { prompt: false, reason: "active_overlay" };
  }

  return { prompt: true, reason: "ok" };
}

export function applySnoozeAction(
  state: UpdatePromptState,
  version: string,
  nowMs: number,
): UpdatePromptState {
  const ver = normalizeVersionStr(version);
  if (!ver) return state;
  return {
    ...state,
    snoozedVersion: ver,
    snoozedUntil: nowMs + UPDATE_SNOOZE_MS,
  };
}

export function applySkipVersionAction(
  state: UpdatePromptState,
  version: string,
): UpdatePromptState {
  const ver = normalizeVersionStr(version);
  if (!ver) return state;
  const next: UpdatePromptState = {
    ...state,
    skippedVersion: ver,
  };
  delete next.snoozedVersion;
  delete next.snoozedUntil;
  return next;
}

export function markCheckedAt(
  state: UpdatePromptState,
  nowMs: number,
): UpdatePromptState {
  return {
    ...state,
    lastCheckedAt: nowMs,
  };
}

export function isServerRestarted(
  bootPayload: { version?: string; csrfToken?: string; instanceId?: string } | null | undefined,
  targetVersion: string,
  previousCsrfToken?: string,
  previousInstanceId?: string,
): boolean {
  if (!bootPayload) return false;
  const ver = normalizeVersionStr(bootPayload.version);
  const target = normalizeVersionStr(targetVersion);
  if (ver && target && compareSemver(ver, target) >= 0) {
    return true;
  }
  if (previousCsrfToken && bootPayload.csrfToken && bootPayload.csrfToken !== previousCsrfToken) {
    return true;
  }
  if (previousInstanceId && bootPayload.instanceId && bootPayload.instanceId !== previousInstanceId) {
    return true;
  }
  return false;
}
