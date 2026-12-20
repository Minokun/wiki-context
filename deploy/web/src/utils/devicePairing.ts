import type {
  DevicePairRequest,
  DevicePairScope,
  DevicePairVaultOption,
} from "../types";

export const DEVICE_PAIR_SCOPES: {
  id: DevicePairScope;
  label: string;
  desc: string;
}[] = [
  { id: "kb:context", label: "知识库检索", desc: "检索本地知识库片段" },
  { id: "kb:ask", label: "知识库问答", desc: "在本地直接综合问答并生成口播" },
  { id: "memory:read", label: "读取本地记忆", desc: "查询你保存在本机的长期记忆" },
  { id: "memory:write", label: "写入本地记忆", desc: "将语音备忘与事实记入本机记忆" },
];

export const PAIR_POLL_ACTIVE_MS = 2000;
export const PAIR_POLL_IDLE_MS = 6000;

const VALID_SCOPE_IDS: readonly DevicePairScope[] = [
  "kb:context",
  "kb:ask",
  "memory:read",
  "memory:write",
];
const VALID_SCOPE_SET = new Set<string>(VALID_SCOPE_IDS);

export interface PairSelection {
  vaults: string[];
  scopes: DevicePairScope[];
}

export type PairSelectionMap = Record<string, PairSelection>;
export type PairExpiryMap = Record<string, number>;

export function formatVerifyCode(code: string): string {
  const clean = String(code || "").replace(/\s+/g, "");
  if (/^\d{6}$/.test(clean)) {
    return `${clean.slice(0, 3)} ${clean.slice(3)}`;
  }
  return clean;
}

export function syncPairSelections(
  prev: PairSelectionMap,
  requests: DevicePairRequest[],
  vaults: DevicePairVaultOption[],
): PairSelectionMap {
  const validVaultIds = vaults.map((v) => String(v.id));
  const validVaultSet = new Set(validVaultIds);
  const next: PairSelectionMap = {};

  for (const req of requests) {
    const rid = req.request_id;
    const existing = prev[rid];
    if (existing) {
      next[rid] = {
        vaults: existing.vaults.filter((id) => validVaultSet.has(id)),
        scopes: existing.scopes.filter((sc) => VALID_SCOPE_SET.has(sc)),
      };
      continue;
    }

    const reqScopes: DevicePairScope[] = [];
    for (const raw of req.requested_scopes || []) {
      const sc = String(raw || "").trim();
      if (VALID_SCOPE_SET.has(sc) && !reqScopes.includes(sc as DevicePairScope)) {
        reqScopes.push(sc as DevicePairScope);
      }
    }
    let defaultScopes: DevicePairScope[] =
      reqScopes.length > 0 ? reqScopes : [...VALID_SCOPE_IDS];
    if (validVaultIds.length === 0) {
      defaultScopes = defaultScopes.filter(
        (sc) => sc !== "kb:context" && sc !== "kb:ask",
      );
    }

    next[rid] = {
      vaults: [...validVaultIds],
      scopes: defaultScopes,
    };
  }

  return next;
}

export function syncPairExpiries(
  requests: DevicePairRequest[],
  nowMs: number,
): PairExpiryMap {
  const out: PairExpiryMap = {};
  for (const req of requests) {
    out[req.request_id] = nowMs + Math.max(0, Number(req.expires_in) || 0) * 1000;
  }
  return out;
}

export function computeRemainingSeconds(
  expiresAtMs: number | undefined,
  fallbackSec: number,
  nowMs: number,
): number {
  if (expiresAtMs !== undefined) {
    return Math.max(0, Math.ceil((expiresAtMs - nowMs) / 1000));
  }
  return Math.max(0, Math.floor(Number(fallbackSec) || 0));
}

export function pruneDismissedPairIds(
  dismissedIds: Set<string>,
  requests: DevicePairRequest[],
): Set<string> {
  const active = new Set(requests.map((r) => r.request_id));
  const next = new Set<string>();
  for (const id of dismissedIds) {
    if (active.has(id)) next.add(id);
  }
  return next;
}

export function shouldAutoOpenPairModal(params: {
  requests: DevicePairRequest[];
  dismissedIds: Set<string>;
  modalOpen: boolean;
  hasOtherOpenModal: boolean;
}): boolean {
  if (params.modalOpen || params.hasOtherOpenModal || params.requests.length === 0) {
    return false;
  }
  return params.requests.some((r) => !params.dismissedIds.has(r.request_id));
}

export function validatePairSelection(selection: PairSelection): {
  valid: boolean;
  error: string;
} {
  if (selection.scopes.length === 0) {
    return { valid: false, error: "请至少勾选一项授权能力" };
  }
  const needsVault =
    selection.scopes.includes("kb:context") || selection.scopes.includes("kb:ask");
  if (needsVault && selection.vaults.length === 0) {
    return { valid: false, error: "启用知识库访问时请至少选择一个授权知识库" };
  }
  return { valid: true, error: "" };
}
