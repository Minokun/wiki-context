import type { LanGatewayStatus } from "../types";

export const SHARE_BASE_URL_STORAGE_KEY = "wctx-share-base-url";
export const DEFAULT_FALLBACK_URL = "http://服务器IP:8090";

export function pickDefaultShareBaseUrl(lan: LanGatewayStatus | null, gatewayBaseUrl?: string): string {
  const lanNonLoopback = (lan?.lan_urls || []).find(
    (u) => u && !u.includes("127.0.0.1") && !u.includes("localhost"),
  );
  const raw =
    lanNonLoopback ||
    lan?.recommended_url ||
    (gatewayBaseUrl && !gatewayBaseUrl.includes("127.0.0.1") ? gatewayBaseUrl : "") ||
    DEFAULT_FALLBACK_URL;
  return raw.replace(/\/+$/, "");
}

export function loadSavedShareBaseUrl(lan: LanGatewayStatus | null, gatewayBaseUrl?: string): string {
  try {
    const saved = localStorage.getItem(SHARE_BASE_URL_STORAGE_KEY);
    if (saved && saved.trim()) return saved.trim().replace(/\/+$/, "");
  } catch {
    // ignore storage errors
  }
  return pickDefaultShareBaseUrl(lan, gatewayBaseUrl);
}

export function saveShareBaseUrl(val: string): void {
  try {
    const trimmed = val.trim();
    if (trimmed) {
      localStorage.setItem(SHARE_BASE_URL_STORAGE_KEY, trimmed);
    } else {
      localStorage.removeItem(SHARE_BASE_URL_STORAGE_KEY);
    }
  } catch {
    // ignore storage errors
  }
}
