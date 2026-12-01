import type { LanGatewayStatus } from "../types";

export const SHARE_BASE_URL_STORAGE_KEY = "wctx-share-base-url";
export const CUSTOM_SHARE_URLS_STORAGE_KEY = "wctx-share-custom-urls";
export const DEFAULT_FALLBACK_URL = "http://服务器IP:8090";

export interface ShareEndpointOption {
  url: string;
  label: string;
  kind: "lan" | "tailscale" | "public" | "custom" | "other";
}

export function isFakeTunUrl(url: string): boolean {
  return /^https?:\/\/198\.(18|19)\.\d{1,3}\.\d{1,3}(?::\d+)?(\/|$)/i.test((url || "").trim());
}

export function isLoopbackUrl(url: string): boolean {
  return /^https?:\/\/(127\.0\.0\.1|localhost|\[::1\]|0\.0\.0\.0)(?::\d+)?(\/|$)/i.test((url || "").trim());
}

export function normalizeShareUrl(raw: string): string {
  const s = (raw || "").trim().replace(/\/+$/, "");
  if (!s) return "";
  if (/^https?:\/\//i.test(s)) return s;
  return `http://${s}`;
}

export function inferEndpointMeta(url: string): { kind: ShareEndpointOption["kind"]; label: string } {
  const clean = normalizeShareUrl(url);
  let host = "";
  try {
    host = new URL(clean).hostname.toLowerCase();
  } catch {
    return { kind: "custom", label: "公网/自定义" };
  }
  const m = host.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
  if (!m) {
    return { kind: "public", label: "域名/自定义" };
  }
  const a = Number(m[1]);
  const b = Number(m[2]);
  if (a === 100 && b >= 64 && b <= 127) {
    return { kind: "tailscale", label: "Tailscale" };
  }
  if (a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168)) {
    return { kind: "lan", label: "局域网" };
  }
  return { kind: "public", label: "公网" };
}

export function getDetectedEndpointCandidates(
  lan: LanGatewayStatus | null,
  gatewayBaseUrl?: string,
): ShareEndpointOption[] {
  const out: ShareEndpointOption[] = [];
  const seen = new Set<string>();
  const add = (rawUrl: string, kindHint?: string, labelHint?: string) => {
    const clean = normalizeShareUrl(rawUrl);
    if (!clean || isLoopbackUrl(clean) || isFakeTunUrl(clean) || seen.has(clean)) return;
    seen.add(clean);
    const inferred = inferEndpointMeta(clean);
    const kind = (kindHint as ShareEndpointOption["kind"]) || inferred.kind;
    const label = labelHint || inferred.label;
    out.push({ url: clean, kind, label });
  };

  for (const item of lan?.endpoint_candidates || []) {
    if (item?.url) add(item.url, item.kind, item.label);
  }
  for (const u of lan?.lan_urls || []) {
    if (u) add(u);
  }
  if (lan?.recommended_url) add(lan.recommended_url);
  if (gatewayBaseUrl) add(gatewayBaseUrl);
  return out;
}

export function pickDefaultShareBaseUrl(lan: LanGatewayStatus | null, gatewayBaseUrl?: string): string {
  const candidates = getDetectedEndpointCandidates(lan, gatewayBaseUrl);
  return candidates[0]?.url || DEFAULT_FALLBACK_URL;
}

export function loadSavedShareBaseUrl(lan: LanGatewayStatus | null, gatewayBaseUrl?: string): string {
  try {
    const saved = localStorage.getItem(SHARE_BASE_URL_STORAGE_KEY);
    if (saved && saved.trim()) {
      const clean = normalizeShareUrl(saved);
      if (isFakeTunUrl(clean)) {
        localStorage.removeItem(SHARE_BASE_URL_STORAGE_KEY);
      } else {
        return clean;
      }
    }
  } catch {
    // ignore storage errors
  }
  return pickDefaultShareBaseUrl(lan, gatewayBaseUrl);
}

export function saveShareBaseUrl(val: string): void {
  try {
    const trimmed = val.trim();
    if (trimmed && !isFakeTunUrl(normalizeShareUrl(trimmed))) {
      localStorage.setItem(SHARE_BASE_URL_STORAGE_KEY, trimmed);
    } else {
      localStorage.removeItem(SHARE_BASE_URL_STORAGE_KEY);
    }
  } catch {
    // ignore storage errors
  }
}

export function loadSavedCustomShareUrls(): string[] {
  try {
    const raw = localStorage.getItem(CUSTOM_SHARE_URLS_STORAGE_KEY);
    if (!raw) return [];
    const arr = JSON.parse(raw);
    if (!Array.isArray(arr)) return [];
    const seen = new Set<string>();
    const out: string[] = [];
    for (const item of arr) {
      const clean = normalizeShareUrl(String(item || ""));
      if (!clean || isFakeTunUrl(clean) || isLoopbackUrl(clean) || seen.has(clean)) continue;
      seen.add(clean);
      out.push(clean);
    }
    return out;
  } catch {
    return [];
  }
}

export function saveCustomShareUrls(urls: string[]): void {
  try {
    const seen = new Set<string>();
    const cleaned: string[] = [];
    for (const u of urls) {
      const c = normalizeShareUrl(u);
      if (!c || isFakeTunUrl(c) || isLoopbackUrl(c) || seen.has(c)) continue;
      seen.add(c);
      cleaned.push(c);
    }
    if (cleaned.length > 0) {
      localStorage.setItem(CUSTOM_SHARE_URLS_STORAGE_KEY, JSON.stringify(cleaned));
    } else {
      localStorage.removeItem(CUSTOM_SHARE_URLS_STORAGE_KEY);
    }
  } catch {
    // ignore storage errors
  }
}
