export const SHANGHAI_TIME_ZONE = "Asia/Shanghai";

const SHANGHAI_FORMATTER = new Intl.DateTimeFormat("en-CA", {
  timeZone: SHANGHAI_TIME_ZONE,
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
});

const NAIVE_ISO_RE = /^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?$/;
const SPACE_OFFSET_ISO_RE = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})$/i;

export function parseTimestamp(input?: string | number | Date | null): Date | null {
  if (input === null || input === undefined) return null;
  if (input instanceof Date) {
    return Number.isNaN(input.getTime()) ? null : input;
  }
  if (typeof input === "number") {
    if (!Number.isFinite(input)) return null;
    const d = new Date(input);
    return Number.isNaN(d.getTime()) ? null : d;
  }
  const raw = String(input).trim();
  if (!raw) return null;
  let normalized = raw;
  if (NAIVE_ISO_RE.test(raw)) {
    normalized = raw.includes("T") || raw.includes(" ") ? `${raw.replace(" ", "T")}+08:00` : `${raw}T00:00:00+08:00`;
  } else if (SPACE_OFFSET_ISO_RE.test(raw)) {
    normalized = raw.replace(" ", "T");
  }
  const d = new Date(normalized);
  return Number.isNaN(d.getTime()) ? null : d;
}

function getShanghaiParts(d: Date): Record<"year" | "month" | "day" | "hour" | "minute" | "second", string> {
  const out: Record<string, string> = {};
  for (const p of SHANGHAI_FORMATTER.formatToParts(d)) {
    if (p.type !== "literal") {
      out[p.type] = p.value;
    }
  }
  return {
    year: out.year || "0000",
    month: out.month || "01",
    day: out.day || "01",
    hour: out.hour === "24" ? "00" : (out.hour || "00"),
    minute: out.minute || "00",
    second: out.second || "00",
  };
}

export function formatShanghaiDateTime(input?: string | number | Date | null, fallback = "—"): string {
  const d = parseTimestamp(input);
  if (!d) {
    return typeof input === "string" && input.trim() ? input.trim() : fallback;
  }
  const p = getShanghaiParts(d);
  return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}:${p.second}`;
}

export function formatShanghaiTime(input?: string | number | Date | null, fallback = "—"): string {
  const d = parseTimestamp(input);
  if (!d) {
    return typeof input === "string" && input.trim() ? input.trim() : fallback;
  }
  const p = getShanghaiParts(d);
  return `${p.hour}:${p.minute}:${p.second}`;
}

export function formatShanghaiHM(input?: string | number | Date | null, fallback = "--:--"): string {
  const d = parseTimestamp(input);
  if (!d) {
    return typeof input === "string" && input.trim() ? input.trim() : fallback;
  }
  const p = getShanghaiParts(d);
  return `${p.hour}:${p.minute}`;
}

export function toShanghaiDatetimeLocalInput(input?: string | null): string {
  const d = parseTimestamp(input);
  if (!d) return "";
  const p = getShanghaiParts(d);
  return `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}`;
}

export function toShanghaiIso(input?: string | number | Date | null): string {
  const d = parseTimestamp(input);
  if (!d) return "";
  const p = getShanghaiParts(d);
  return `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}:${p.second}+08:00`;
}
