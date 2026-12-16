/** Zero-dependency pure TypeScript Markdown parser with strict citation-range filtering. */

export type InlineToken =
  | { kind: "text"; text: string }
  | { kind: "code"; text: string }
  | { kind: "bold"; text: string }
  | { kind: "italic"; text: string }
  | { kind: "strike"; text: string }
  | { kind: "link"; label: string; href: string }
  | { kind: "image"; alt: string; src: string }
  | { kind: "vault_image"; alt: string; citationN: number; asset: string }
  | { kind: "math_inline"; text: string }
  | { kind: "citation_group"; nums: number[] };

export type TableAlignment = "left" | "center" | "right" | null;

export type CalloutVariant = "note" | "tip" | "important" | "warning" | "caution";

export type MarkdownBlock =
  | { kind: "code"; lang: string; text: string }
  | { kind: "mermaid"; text: string; closed?: boolean }
  | { kind: "chart"; variant: "chart" | "echarts"; text: string; closed?: boolean }
  | { kind: "math"; text: string; closed?: boolean }
  | { kind: "heading"; level: 1 | 2 | 3 | 4 | 5 | 6; text: string; id: string }
  | { kind: "hr" }
  | { kind: "blockquote"; lines: string[] }
  | { kind: "callout"; variant: CalloutVariant; title?: string; lines: string[] }
  | { kind: "table"; headers: string[]; alignments: TableAlignment[]; rows: string[][] }
  | { kind: "ul"; items: string[]; indents?: number[]; itemKinds?: ("ul" | "ol")[] }
  | { kind: "ol"; items: string[]; start: number; indents?: number[]; itemKinds?: ("ul" | "ol")[] }
  | { kind: "paragraph"; text: string };

const HEADING_RE = /^(#{1,6})\s+(.+?)\s*$/;
const HR_RE = /^\s*(?:-\s*){3,}$|^\s*(?:\*\s*){3,}$|^\s*(?:_\s*){3,}$/;
const UL_RE = /^(\s*)[-*+]\s+(.*)$/;
const OL_RE = /^(\s*)(\d+)\.\s+(.*)$/;
const QUOTE_RE = /^\s*>\s?(.*)$/;
const CALLOUT_HEAD_RE = /^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\](?:\s+(.*))?$/i;
const TABLE_SEP_RE = /^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*$/;
const FENCE_OPEN_RE = /^\s*```([^\n`]*)$/;
const FENCE_CLOSE_RE = /^\s*```\s*$/;
const MATH_SINGLE_LINE_RE = /^\s*\$\$(.+?)\$\$\s*$/;
const MATH_OPEN_RE = /^\s*\$\$\s*$/;
const MATH_CLOSE_RE = /^\s*\$\$\s*$/;

const INLINE_RE =
  /(`[^`\n]+`|!\[[^\]\n]*\]\([^)\s\n]+\)|\[[^\]\n]+\]\([^)\s\n]+\)|~~[^~\n]+~~|\*\*[^*\n]+\*\*|__(?!\s)[^_\n]+(?<!\s)__|\*(?!\s)[^*\n]+(?<!\s)\*|(?<!\\)\$(?!\s)(?:[^$\n\\]|\\.)+?(?<!\s)\$(?!\d)|\[(?:\d+(?:\s*[,，、]\s*\d+)*)\])/g;

const SAFE_DATA_IMAGE_RE = /^data:image\/(?:png|jpe?g|gif|webp|bmp|avif);base64,[A-Za-z0-9+/=]+$/i;
const WCTX_ASSET_RE = /^wctx-asset:\/\/(\d+)\/([^/?#\\\s]+)$/i;

/** Parse internal `wctx-asset://<citationN>/<asset>` image URLs while blocking path traversal. */
export function parseWctxAssetUrl(
  rawSrc: string,
): { citationN: number; asset: string } | null {
  const s = rawSrc.trim();
  const m = s.match(WCTX_ASSET_RE);
  if (!m) return null;
  const citationN = Number(m[1]);
  if (!Number.isInteger(citationN) || citationN <= 0) return null;
  let asset: string;
  try {
    asset = decodeURIComponent(m[2]).trim();
  } catch {
    return null;
  }
  if (
    !asset ||
    asset.length > 200 ||
    asset.includes("..") ||
    asset.includes("/") ||
    asset.includes("\\") ||
    /[\x00-\x1f]/.test(asset)
  ) {
    return null;
  }
  return { citationN, asset };
}

/** Collect `vault_id::source::asset` keys already rendered inline via `wctx-asset://` in `markdown`. */
export function extractInlineVaultAssetKeys(
  markdown: string,
  citations: ReadonlyArray<{ n: number; vault_id?: string; source?: string }>,
): Set<string> {
  const keys = new Set<string>();
  if (!markdown || !citations || citations.length === 0) return keys;
  const byN = new Map<number, { vault_id?: string; source?: string }>();
  for (const c of citations) {
    if (Number.isInteger(c.n) && c.n > 0) {
      byN.set(c.n, c);
    }
  }
  const re = /!\[[^\]\n]*\]\((wctx-asset:\/\/[^)\s\n]+)\)/gi;
  let m: RegExpExecArray | null;
  while ((m = re.exec(markdown)) !== null) {
    const parsed = parseWctxAssetUrl(m[1]);
    if (!parsed) continue;
    const cit = byN.get(parsed.citationN);
    if (!cit || !cit.vault_id || !cit.source) continue;
    keys.add(`${cit.vault_id}::${cit.source}::${parsed.asset}`);
  }
  return keys;
}

function isSafeHttpUrl(rawHref: string): boolean {
  const s = rawHref.trim();
  if (!/^https?:\/\//i.test(s)) return false;
  try {
    const parsed = new URL(s);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

/** Allow only HTTPS URLs (or local loopback HTTP) and safe raster data:image/*;base64 URIs. */
export function isSafeImageUrl(rawSrc: string): boolean {
  const s = rawSrc.trim();
  if (!s) return false;
  if (SAFE_DATA_IMAGE_RE.test(s)) return true;
  if (/^https:\/\//i.test(s)) {
    try {
      return new URL(s).protocol === "https:";
    } catch {
      return false;
    }
  }
  if (/^http:\/\/(?:127\.0\.0\.1|localhost)(?::\d+)?\//i.test(s)) {
    try {
      const u = new URL(s);
      return u.protocol === "http:" && (u.hostname === "127.0.0.1" || u.hostname === "localhost");
    } catch {
      return false;
    }
  }
  return false;
}

/** Generate a stable URL-safe anchor slug for headings (supports Unicode/CJK and English). */
export function slugifyHeading(rawText: string): string {
  const plain = rawText
    .replace(/`([^`]*)`/g, "$1")
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
    .replace(/[*_~]+/g, "")
    .trim()
    .toLowerCase();

  const slug = plain
    .replace(/[^\p{L}\p{N}\s_-]/gu, "")
    .replace(/[\s_]+/g, "-")
    .replace(/-+/g, "-")
    .replace(/^-|-$/g, "");

  return slug || "section";
}

function splitTableCells(line: string): string[] {
  const raw = line.trim();
  const stripped = raw.replace(/^\|/, "").replace(/\|$/, "");
  const cells: string[] = [];
  let cur = "";
  for (let i = 0; i < stripped.length; i += 1) {
    const ch = stripped[i];
    if (ch === "\\" && i + 1 < stripped.length && stripped[i + 1] === "|") {
      cur += "|";
      i += 1;
    } else if (ch === "|") {
      cells.push(cur.trim());
      cur = "";
    } else {
      cur += ch;
    }
  }
  cells.push(cur.trim());
  return cells;
}

function parseTableAlignments(sepLine: string): TableAlignment[] {
  return splitTableCells(sepLine).map((cell) => {
    const trimmed = cell.trim();
    const left = trimmed.startsWith(":");
    const right = trimmed.endsWith(":");
    if (left && right) return "center";
    if (left) return "left";
    if (right) return "right";
    return null;
  });
}

function isTableStart(lines: string[], idx: number): boolean {
  if (idx + 1 >= lines.length) return false;
  const headerLine = lines[idx];
  const sepLine = lines[idx + 1];
  if (!headerLine.includes("|") || !TABLE_SEP_RE.test(sepLine)) return false;
  const headers = splitTableCells(headerLine);
  const aligns = parseTableAlignments(sepLine);
  return headers.length > 0 && headers.length === aligns.length;
}

function padRowCells(cells: string[], targetLen: number): string[] {
  if (cells.length === targetLen) return cells;
  if (cells.length > targetLen) return cells.slice(0, targetLen);
  return [...cells, ...Array.from({ length: targetLen - cells.length }, () => "")];
}

function indentLevel(leadingSpaces: string): number {
  const width = leadingSpaces.replace(/\t/g, "  ").length;
  return Math.floor(width / 2);
}

/** Parse inline formatting (`code`, **bold**, __bold__, *italic*, ~~strike~~, ![img](url), [label](https), $math$, [n] citations). */
export function parseInlineTokens(
  segment: string,
  validCitations: ReadonlySet<number>,
): InlineToken[] {
  if (!segment) return [];
  const out: InlineToken[] = [];
  const re = new RegExp(INLINE_RE.source, "g");
  let last = 0;
  let m: RegExpExecArray | null;

  const pushText = (txt: string) => {
    if (!txt) return;
    const prev = out[out.length - 1];
    if (prev && prev.kind === "text") {
      prev.text += txt;
    } else {
      out.push({ kind: "text", text: txt });
    }
  };

  while ((m = re.exec(segment)) !== null) {
    if (m.index > last) {
      pushText(segment.slice(last, m.index));
    }
    const tok = m[0];
    if (tok.startsWith("`") && tok.endsWith("`") && tok.length >= 2) {
      const inner = tok.slice(1, -1).trim();
      if (/^(?:\[\d+(?:\s*[,，、]\s*\d+)*\])+$/.test(inner)) {
        const nums: number[] = [];
        for (const dm of inner.matchAll(/\d+/g)) {
          const n = Number(dm[0]);
          if (Number.isInteger(n) && n > 0) nums.push(n);
        }
        if (nums.length > 0 && nums.every((n) => validCitations.has(n))) {
          out.push({ kind: "citation_group", nums });
          last = m.index + tok.length;
          continue;
        }
      }
      const vaCodeM = inner.match(/^!\[([^\]\n]*)\]\((wctx-asset:\/\/[^)\s\n]+)\)$/i);
      if (vaCodeM) {
        const va = parseWctxAssetUrl(vaCodeM[2]);
        if (va && validCitations.has(va.citationN)) {
          out.push({
            kind: "vault_image",
            alt: vaCodeM[1],
            citationN: va.citationN,
            asset: va.asset,
          });
          last = m.index + tok.length;
          continue;
        }
      }
      out.push({ kind: "code", text: tok.slice(1, -1) });
    } else if (tok.startsWith("![") && tok.includes("](") && tok.endsWith(")")) {
      const sepIdx = tok.indexOf("](");
      const alt = tok.slice(2, sepIdx);
      const src = tok.slice(sepIdx + 2, -1);
      const va = parseWctxAssetUrl(src);
      if (va) {
        if (validCitations.has(va.citationN)) {
          out.push({
            kind: "vault_image",
            alt,
            citationN: va.citationN,
            asset: va.asset,
          });
        } else if (alt.trim()) {
          pushText(alt.trim());
        }
      } else if (isSafeImageUrl(src)) {
        out.push({ kind: "image", alt, src: src.trim() });
      } else {
        pushText(tok);
      }
    } else if (tok.startsWith("[") && tok.includes("](") && tok.endsWith(")")) {
      const sepIdx = tok.indexOf("](");
      const label = tok.slice(1, sepIdx);
      const href = tok.slice(sepIdx + 2, -1);
      if (label && isSafeHttpUrl(href)) {
        out.push({ kind: "link", label, href });
      } else {
        pushText(tok);
      }
    } else if (tok.startsWith("~~") && tok.endsWith("~~") && tok.length >= 4) {
      out.push({ kind: "strike", text: tok.slice(2, -2) });
    } else if (
      ((tok.startsWith("**") && tok.endsWith("**")) || (tok.startsWith("__") && tok.endsWith("__"))) &&
      tok.length >= 4
    ) {
      out.push({ kind: "bold", text: tok.slice(2, -2) });
    } else if (tok.startsWith("*") && tok.endsWith("*") && tok.length >= 2) {
      out.push({ kind: "italic", text: tok.slice(1, -1) });
    } else if (tok.startsWith("$") && tok.endsWith("$") && tok.length >= 3 && !tok.startsWith("$$")) {
      out.push({ kind: "math_inline", text: tok.slice(1, -1) });
    } else if (tok.startsWith("[") && tok.endsWith("]")) {
      const nums = tok
        .slice(1, -1)
        .split(/[,，、]/)
        .map((s) => Number(s.trim()))
        .filter((n) => Number.isInteger(n) && n > 0 && validCitations.has(n));
      if (nums.length === 0) {
        // Out-of-range or suppressed citation marker -> keep as literal plain text
        pushText(tok);
      } else {
        out.push({ kind: "citation_group", nums: Array.from(new Set(nums)) });
      }
    } else {
      pushText(tok);
    }
    last = re.lastIndex;
  }

  if (last < segment.length) {
    pushText(segment.slice(last));
  }
  return out;
}

/** Parse Markdown text into structural blocks (code, mermaid, chart, math, headings with slug, callouts, hr, tables, nested lists, blockquotes, paragraphs). */
export function parseMarkdownBlocks(rawText: string): MarkdownBlock[] {
  const src = String(rawText || "").replace(/\r\n?/g, "\n");
  if (!src.trim()) return [];

  const blocks: MarkdownBlock[] = [];
  const lines = src.split("\n");
  const seenSlugs = new Map<string, number>();
  let i = 0;

  const nextHeadingId = (headingText: string): string => {
    const base = slugifyHeading(headingText);
    const count = seenSlugs.get(base) ?? 0;
    seenSlugs.set(base, count + 1);
    return count === 0 ? base : `${base}-${count}`;
  };

  while (i < lines.length) {
    const line = lines[i];

    // Blank line separator
    if (!line.trim()) {
      i += 1;
      continue;
    }

    // Fenced code block ```lang ... ``` (plus mermaid / chart / echarts recognition)
    const fenceMatch = line.match(FENCE_OPEN_RE);
    if (fenceMatch) {
      const lang = (fenceMatch[1] || "").trim().split(/\s+/)[0] || "";
      const normLang = lang.toLowerCase();
      const codeLines: string[] = [];
      i += 1;
      while (i < lines.length && !FENCE_CLOSE_RE.test(lines[i])) {
        codeLines.push(lines[i]);
        i += 1;
      }
      const closed = i < lines.length && FENCE_CLOSE_RE.test(lines[i]);
      if (closed) {
        i += 1;
      }
      const content = codeLines.join("\n");
      if (normLang === "mermaid") {
        blocks.push(closed ? { kind: "mermaid", text: content } : { kind: "mermaid", text: content, closed: false });
      } else if (normLang === "chart" || normLang === "echarts") {
        blocks.push(
          closed
            ? { kind: "chart", variant: normLang, text: content }
            : { kind: "chart", variant: normLang, text: content, closed: false },
        );
      } else {
        blocks.push({ kind: "code", lang, text: content });
      }
      continue;
    }

    // Block-level LaTeX math: single line $$...$$ or multi-line $$ ... $$
    const mathSingle = line.match(MATH_SINGLE_LINE_RE);
    if (mathSingle && !mathSingle[1].includes("$$")) {
      blocks.push({ kind: "math", text: mathSingle[1].trim() });
      i += 1;
      continue;
    }
    if (MATH_OPEN_RE.test(line)) {
      const mathLines: string[] = [];
      i += 1;
      while (i < lines.length && !MATH_CLOSE_RE.test(lines[i])) {
        mathLines.push(lines[i]);
        i += 1;
      }
      const closed = i < lines.length && MATH_CLOSE_RE.test(lines[i]);
      if (closed) {
        i += 1;
      }
      const content = mathLines.join("\n").trim();
      blocks.push(closed ? { kind: "math", text: content } : { kind: "math", text: content, closed: false });
      continue;
    }

    // ATX Heading (# ... ######) with deduplicated anchor slug ID
    const hMatch = line.match(HEADING_RE);
    if (hMatch) {
      const level = Math.min(6, Math.max(1, hMatch[1].length)) as 1 | 2 | 3 | 4 | 5 | 6;
      const text = hMatch[2].trim();
      blocks.push({ kind: "heading", level, text, id: nextHeadingId(text) });
      i += 1;
      continue;
    }

    // Horizontal Rule (--- / *** / ___) - check before unordered list so `* * *` or `---` parses as hr
    if (HR_RE.test(line)) {
      blocks.push({ kind: "hr" });
      i += 1;
      continue;
    }

    // Blockquote (> ...) & GitHub Callout (> [!NOTE] / [!TIP] / [!IMPORTANT] / [!WARNING] / [!CAUTION])
    if (QUOTE_RE.test(line)) {
      const qLines: string[] = [];
      while (i < lines.length) {
        const qm = lines[i].match(QUOTE_RE);
        if (!qm) break;
        qLines.push(qm[1]);
        i += 1;
      }
      const firstLine = qLines[0]?.trim() || "";
      const calloutMatch = firstLine.match(CALLOUT_HEAD_RE);
      if (calloutMatch) {
        const variant = calloutMatch[1].toLowerCase() as CalloutVariant;
        const customTitle = (calloutMatch[2] || "").trim();
        const bodyLines = qLines.slice(1);
        blocks.push({
          kind: "callout",
          variant,
          ...(customTitle ? { title: customTitle } : {}),
          lines: bodyLines,
        });
      } else {
        blocks.push({ kind: "blockquote", lines: qLines });
      }
      continue;
    }

    // GFM Pipe Table
    if (isTableStart(lines, i)) {
      const headers = splitTableCells(lines[i]);
      const alignments = parseTableAlignments(lines[i + 1]);
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length) {
        const cur = lines[i];
        if (!cur.trim() || !cur.includes("|") || FENCE_OPEN_RE.test(cur) || HEADING_RE.test(cur)) {
          break;
        }
        rows.push(padRowCells(splitTableCells(cur), headers.length));
        i += 1;
      }
      blocks.push({ kind: "table", headers, alignments, rows });
      continue;
    }

    // Unordered list (- / * / +), including nested ul/ol sub-items with indentation
    if (UL_RE.test(line)) {
      const items: string[] = [];
      const indents: number[] = [];
      const itemKinds: ("ul" | "ol")[] = [];
      let hasMixed = false;
      while (i < lines.length && !HR_RE.test(lines[i])) {
        const um = lines[i].match(UL_RE);
        if (um) {
          indents.push(indentLevel(um[1]));
          items.push(um[2]);
          itemKinds.push("ul");
          i += 1;
          continue;
        }
        const om = lines[i].match(OL_RE);
        if (om && indentLevel(om[1]) > 0) {
          indents.push(indentLevel(om[1]));
          items.push(om[3]);
          itemKinds.push("ol");
          hasMixed = true;
          i += 1;
          continue;
        }
        break;
      }
      blocks.push({
        kind: "ul",
        items,
        ...(indents.some((n) => n > 0) ? { indents } : {}),
        ...(hasMixed ? { itemKinds } : {}),
      });
      continue;
    }

    // Ordered list (1. 2. ...), including nested ol/ul sub-items with indentation
    const olFirst = line.match(OL_RE);
    if (olFirst) {
      const start = Math.max(1, Number(olFirst[2]) || 1);
      const items: string[] = [];
      const indents: number[] = [];
      const itemKinds: ("ul" | "ol")[] = [];
      let hasMixed = false;
      while (i < lines.length) {
        const om = lines[i].match(OL_RE);
        if (om) {
          indents.push(indentLevel(om[1]));
          items.push(om[3]);
          itemKinds.push("ol");
          i += 1;
          continue;
        }
        const um = lines[i].match(UL_RE);
        if (um && indentLevel(um[1]) > 0 && !HR_RE.test(lines[i])) {
          indents.push(indentLevel(um[1]));
          items.push(um[2]);
          itemKinds.push("ul");
          hasMixed = true;
          i += 1;
          continue;
        }
        break;
      }
      blocks.push({
        kind: "ol",
        items,
        start,
        ...(indents.some((n) => n > 0) ? { indents } : {}),
        ...(hasMixed ? { itemKinds } : {}),
      });
      continue;
    }

    // Paragraph (coalesce contiguous plain lines until blank or structural block start)
    const pLines: string[] = [];
    while (i < lines.length) {
      const cur = lines[i];
      if (!cur.trim()) break;
      if (
        FENCE_OPEN_RE.test(cur) ||
        MATH_OPEN_RE.test(cur) ||
        MATH_SINGLE_LINE_RE.test(cur) ||
        HEADING_RE.test(cur) ||
        HR_RE.test(cur) ||
        QUOTE_RE.test(cur) ||
        isTableStart(lines, i) ||
        UL_RE.test(cur) ||
        OL_RE.test(cur)
      ) {
        break;
      }
      pLines.push(cur);
      i += 1;
    }
    if (pLines.length > 0) {
      blocks.push({ kind: "paragraph", text: pLines.join("\n") });
    } else {
      i += 1;
    }
  }

  return blocks;
}
