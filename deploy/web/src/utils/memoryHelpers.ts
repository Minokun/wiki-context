export interface MemoryListTemporalParams {
  as_of?: string;
  time_from?: string;
  time_to?: string;
}

const DATE_PREFIX_RE = /^(\d{4}-\d{2}-\d{2})/;
const FULL_DAY_START_RE = /T00:00:00(?:\.0+)?(?:Z|[+-]\d{2}:?\d{2})?$/i;
const FULL_DAY_END_RE = /T23:59:59(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?$/i;
const ISO_HM_RE = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/;
const TZ_SUFFIX_RE = /(?:Z|[+-]\d{2}:?\d{2})$/i;

function getShanghaiDateTimeParts(d: Date): Record<string, string> {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
  }).formatToParts(d);
  const map: Record<string, string> = {};
  for (const p of parts) {
    if (p.type !== "literal") map[p.type] = p.value;
  }
  if (map.hour === "24") map.hour = "00";
  return map;
}

/**
 * Strip HTML comments (e.g. portrait block/evidence markers) so rendered Markdown
 * stays readable to users while leaving PORTRAIT.md untouched on disk.
 */
export function stripHtmlCommentsForMarkdown(raw: string): string {
  if (!raw) return "";
  return raw
    .replace(/<!--[\s\S]*?-->/g, "")
    .replace(/[ \t]+\n/g, "\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

/**
 * Convert an ISO timestamp or date string into a YYYY-MM-DD value suitable for
 * HTML `<input type="date">`, avoiding timezone off-by-one shifts.
 */
export function toDateInputValue(raw?: string | null): string {
  if (!raw) return "";
  const trimmed = raw.trim();
  if (!trimmed) return "";
  const direct = DATE_PREFIX_RE.exec(trimmed);
  if (direct && !TZ_SUFFIX_RE.test(trimmed)) {
    return direct[1];
  }
  const d = new Date(trimmed);
  if (Number.isNaN(d.getTime())) {
    return direct ? direct[1] : "";
  }
  const map = getShanghaiDateTimeParts(d);
  return `${map.year}-${map.month}-${map.day}`;
}

function formatEventEndpoint(raw: string, isEnd: boolean): string {
  const trimmed = raw.trim();
  if (!trimmed) return "";
  const dateOnly = toDateInputValue(trimmed);
  if (!trimmed.includes("T") && !trimmed.includes(" ")) {
    return dateOnly || trimmed;
  }
  if (TZ_SUFFIX_RE.test(trimmed)) {
    const d = new Date(trimmed);
    if (!Number.isNaN(d.getTime())) {
      const p = getShanghaiDateTimeParts(d);
      const isStartSentinel = !isEnd && p.hour === "00" && p.minute === "00" && p.second === "00";
      const isEndSentinel = isEnd && p.hour === "23" && p.minute === "59" && p.second === "59";
      if (isStartSentinel || isEndSentinel) {
        return `${p.year}-${p.month}-${p.day}`;
      }
      return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}`;
    }
  }
  if (isEnd ? FULL_DAY_END_RE.test(trimmed) : FULL_DAY_START_RE.test(trimmed)) {
    return dateOnly || trimmed;
  }
  const m = ISO_HM_RE.exec(trimmed);
  if (m && dateOnly) {
    return `${dateOnly} ${m[2]}`;
  }
  return dateOnly || trimmed;
}

/**
 * Human-readable event time label for a memory card. Returns "" when neither
 * `occurred_start` nor `occurred_end` is present.
 */
export function formatOccurredRange(start?: string | null, end?: string | null): string {
  const sRaw = (start || "").trim();
  const eRaw = (end || "").trim();
  if (!sRaw && !eRaw) return "";
  if (sRaw && eRaw) {
    const sDate = toDateInputValue(sRaw);
    const eDate = toDateInputValue(eRaw);
    const sLabel = formatEventEndpoint(sRaw, false);
    const eLabel = formatEventEndpoint(eRaw, true);
    if (
      sDate &&
      sDate === eDate &&
      (sLabel === sDate || FULL_DAY_START_RE.test(sRaw)) &&
      (eLabel === eDate || FULL_DAY_END_RE.test(eRaw))
    ) {
      return `事件 ${sDate}`;
    }
    return `事件 ${sLabel} ~ ${eLabel}`;
  }
  if (sRaw) {
    return `事件 ${formatEventEndpoint(sRaw, false)} 起`;
  }
  return `事件截至 ${formatEventEndpoint(eRaw, true)}`;
}

/** Return badge text like "×3" when proof_count >= 2, otherwise null. */
export function formatProofBadge(proofCount?: number | null): string | null {
  if (typeof proofCount !== "number" || !Number.isFinite(proofCount)) return null;
  const n = Math.floor(proofCount);
  return n >= 2 ? `×${n}` : null;
}

/** Build the query string for GET /api/memory/list including optional temporal filters. */
export function buildMemoryListQuery(params: {
  vault_id: string;
  status?: string;
  kind?: string;
  scope?: string;
  q?: string;
  sort?: string;
  temporal?: MemoryListTemporalParams;
}): string {
  const qs = new URLSearchParams();
  qs.set("vault_id", params.vault_id);
  qs.set("status", params.status ?? "all");
  qs.set("kind", params.kind ?? "all");
  qs.set("scope", params.scope ?? "all");
  qs.set("q", params.q ?? "");
  qs.set("sort", params.sort ?? "default");
  const asOf = params.temporal?.as_of?.trim();
  const timeFrom = params.temporal?.time_from?.trim();
  const timeTo = params.temporal?.time_to?.trim();
  if (asOf) qs.set("as_of", asOf);
  if (timeFrom) qs.set("time_from", timeFrom);
  if (timeTo) qs.set("time_to", timeTo);
  return qs.toString();
}

/** Count tracked source notes inside a portrait manifest payload. */
export function countPortraitManifestEntries(
  manifest?: Record<string, unknown> | null,
): number {
  if (!manifest || typeof manifest !== "object") return 0;
  const nested = manifest.manifest;
  const target =
    nested && typeof nested === "object" && !Array.isArray(nested)
      ? (nested as Record<string, unknown>)
      : manifest;
  return Object.keys(target).filter((k) => k !== "last_evaluated_at").length;
}
